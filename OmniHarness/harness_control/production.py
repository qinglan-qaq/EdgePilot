"""Production wiring for the harness control plane (spec §10.2, Task 3).

Run with uvicorn's factory mode so importing this module never builds a runtime
or connects to anything::

    uvicorn harness_control.production:create_production_app --factory \\
        --host 0.0.0.0 --port 8100

Environment:
- ``HARNESS_ENGINE_URL`` / ``HARNESS_ENGINE_TOKEN``: workspace-engine.
- ``HARNESS_STATE_DB``: SQLite state store path (shared singleton).
- ``HARNESS_TRACE_ROOT``: trace directory root (shared singleton recorder).
- ``HARNESS_LLM_URL`` / ``HARNESS_LLM_TOKEN``: OpenAI-compatible endpoint.
- ``HARNESS_CONTROL_TOKEN``: Bearer token for this control plane.
- ``HARNESS_SYNC_DB``: SQLite path for the co-hosted sync gateway index.
- ``HARNESS_SYNC_TOKEN``: Bearer token for edge sync (shared with the daemon).
"""

from __future__ import annotations

import inspect
import logging
import os
import threading
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI

from eval.recorder import TraceRecorder
from eval.replayer import TrajectoryReplayer
from runtime.engine import HarnessRuntime
from runtime.models import HarnessError, LLMResponse
from runtime.state_store import SQLiteStateStore
from workspace.engine_client import EngineClient
from workspace.sync_server import create_sync_router
from workspace.sync_store import SyncStore

from .app import create_app
from .service import HarnessControlService
from .tools import SandboxToolRegistry
from .workspace_http import EngineSandbox, EngineWorkspace, EngineWorkspaceOps

logger = logging.getLogger(__name__)

_STORE: SQLiteStateStore | None = None
_RECORDER: TraceRecorder | None = None
_SINGLETON_LOCK = threading.Lock()


def _required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"{name} is not configured")
    return value


def _state_store() -> SQLiteStateStore:
    global _STORE
    if _STORE is None:
        with _SINGLETON_LOCK:
            if _STORE is None:
                _STORE = SQLiteStateStore(_required_env("HARNESS_STATE_DB"))
    return _STORE


def _trace_recorder() -> TraceRecorder:
    global _RECORDER
    if _RECORDER is None:
        with _SINGLETON_LOCK:
            if _RECORDER is None:
                _RECORDER = TraceRecorder(
                    Path(_required_env("HARNESS_TRACE_ROOT"))
                )
    return _RECORDER


def _tool_payload(spec: Any) -> dict[str, Any]:
    if isinstance(spec, dict):
        name = spec.get("name")
        description = spec.get("description", "")
        parameters = spec.get("input_schema") or {}
    else:
        name = getattr(spec, "name", None)
        description = getattr(spec, "description", "")
        parameters = getattr(spec, "input_schema", None) or {}
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": parameters
            or {"type": "object", "properties": {}},
        },
    }


def _normalise_tool_calls(raw: Any) -> list[Any]:
    """Flatten OpenAI's nested function calls to the runtime's shape.

    ``HarnessRuntime._normalise_tool_calls`` reads top-level ``name`` and
    ``arguments``.  Legacy entries are passed through untouched and malformed
    entries become nameless objects so the runtime (not this transport
    adapter) rejects them with a typed error.
    """
    calls: list[Any] = []
    for item in raw or []:
        if not isinstance(item, dict):
            # ``LLMResponse.tool_calls`` only holds objects.  Keep a marker so
            # the runtime still sees an entry and rejects it with a typed
            # ``invalid_tool_call`` instead of this adapter crashing.
            calls.append({"name": None, "arguments": None})
            continue
        function = item.get("function")
        if not isinstance(function, dict):
            calls.append(item)
            continue
        calls.append(
            {
                "id": item.get("id"),
                "name": function.get("name"),
                "arguments": function.get("arguments"),
            }
        )
    return calls


class HttpLLM:
    """Single-request OpenAI-compatible chat-completions client."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        model: str = "omniharness",
        timeout_sec: float = 60.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.transport = transport
        self.model = model
        self.timeout_sec = timeout_sec

    @property
    def endpoint(self) -> str:
        return f"{self.base_url}/v1/chat/completions"

    async def complete(
        self,
        messages: list[dict],
        tools: list[Any] | None = None,
        *,
        run_id: str | None = None,
        step_id: str | None = None,
    ) -> LLMResponse:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [dict(message) for message in messages],
        }
        openai_tools = [_tool_payload(spec) for spec in tools or []]
        if openai_tools:
            payload["tools"] = openai_tools
            payload["tool_choice"] = "auto"

        headers = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            async with httpx.AsyncClient(
                transport=self.transport, timeout=self.timeout_sec
            ) as client:
                response = await client.post(
                    self.endpoint, json=payload, headers=headers
                )
        except httpx.HTTPError as exc:
            raise HarnessError(
                "llm_unreachable",
                f"LLM request failed: {exc}",
                retryable=True,
            ) from exc

        if response.status_code >= 400:
            code = "llm_http_error"
            message = f"LLM returned {response.status_code}"
            detail: dict[str, Any] = {}
            retryable = response.status_code >= 500
            try:
                body = response.json()
            except ValueError:
                body = None
            if isinstance(body, dict):
                code = str(body.get("code") or code)
                message = str(body.get("message") or message)
                if isinstance(body.get("detail"), dict):
                    detail = body["detail"]
                retryable = bool(body.get("retryable")) or retryable
            raise HarnessError(
                code, message, retryable=retryable, detail=detail
            )

        try:
            body = response.json()
        except ValueError as exc:
            raise HarnessError(
                "llm_invalid_response",
                "LLM returned a non-JSON body",
                retryable=True,
            ) from exc
        choices = body.get("choices") if isinstance(body, dict) else None
        message = (
            choices[0].get("message") if choices else {}
        ) or {}
        content = message.get("content")
        if content is not None and not isinstance(content, str):
            content = str(content)
        return LLMResponse(
            content=content,
            tool_calls=_normalise_tool_calls(message.get("tool_calls")),
            usage=dict(body.get("usage") or {}),
            raw=body if isinstance(body, dict) else None,
            model=str(body.get("model") or self.model),
        )


class RecorderTraceLifecycle:
    """Trace lifecycle that records initial/final workspace commits."""

    def __init__(self, recorder: Any, workspace_ops: Any) -> None:
        self.recorder = recorder
        self.workspace_ops = workspace_ops
        self._workspace_by_trace: dict[str, str] = {}

    async def _head(self, workspace_id: str) -> str | None:
        value = self.workspace_ops.head(workspace_id)
        if inspect.isawaitable(value):
            value = await value
        return value if isinstance(value, str) else None

    async def start(self, run_id: str, workspace_id: str) -> str:
        initial_commit = await self._head(workspace_id)
        trace_id = await self.recorder.start_trace(
            run_id, workspace_id, initial_commit
        )
        self._workspace_by_trace[trace_id] = workspace_id
        return trace_id

    async def close(self, trace_id: str, status: str) -> None:
        final_commit: str | None = None
        workspace_id = self._workspace_by_trace.pop(trace_id, None)
        if workspace_id is not None:
            try:
                final_commit = await self._head(workspace_id)
            except Exception:
                logger.warning(
                    "could not resolve final commit for trace %s",
                    trace_id,
                    exc_info=True,
                )
        try:
            await self.recorder.close(trace_id, status, final_commit)
        except Exception:
            logger.exception("failed to close trace %s", trace_id)


def build_runtime(workspace_id: str) -> HarnessRuntime:
    """Build one runtime bound to ``workspace_id`` (one per run)."""
    engine_url = _required_env("HARNESS_ENGINE_URL")
    engine_token = _required_env("HARNESS_ENGINE_TOKEN")
    llm_url = _required_env("HARNESS_LLM_URL")
    llm_token = os.environ.get("HARNESS_LLM_TOKEN", "")

    store = _state_store()
    recorder = _trace_recorder()
    workspace = EngineWorkspace(engine_url, engine_token, workspace_id)
    sandbox = EngineSandbox(engine_url, engine_token, workspace_id)
    tools = SandboxToolRegistry(
        workspace, sandbox, workspace_id=workspace_id
    )
    llm = HttpLLM(llm_url, llm_token)
    runtime = HarnessRuntime(
        store, llm, tools, workspace, sandbox, tracer=recorder
    )
    # Control-plane shutdown hook: the service calls this once on terminal.
    runtime.aclose = sandbox.close
    return runtime


def _build_replayer(
    engine_url: str,
    engine_token: str,
    trace_root: str | Path,
) -> TrajectoryReplayer:
    """Assemble a replayer without touching the live trace recorder."""

    def runtime_factory(*, tools, llm, workspace=None):
        return HarnessRuntime(
            store=_state_store(),
            llm=llm,
            tools=tools,
            workspace=workspace,
            sandbox=None,
            tracer=None,
        )

    replay_workspace = EngineWorkspace(
        engine_url, engine_token, "replay"
    )
    replay_sandbox = EngineSandbox(engine_url, engine_token, "replay")
    tool_registry = SandboxToolRegistry(
        replay_workspace, replay_sandbox, workspace_id="replay"
    )

    def snapshotter_factory(workspace_id: str) -> EngineWorkspace:
        return EngineWorkspace(engine_url, engine_token, workspace_id)

    # Live replay only.  Mock replay uses _ReadOnlyReplayWorkspace and must
    # never construct or call a real workspace snapshotter.
    snapshotter_factory.live_only = True  # type: ignore[attr-defined]

    return TrajectoryReplayer(
        trace_root=Path(trace_root),
        runtime_factory=runtime_factory,
        tool_registry=tool_registry,
        sandbox_manager=replay_sandbox,
        snapshotter_factory=snapshotter_factory,
        llm_factory=lambda: HttpLLM(
            _required_env("HARNESS_LLM_URL"),
            os.environ.get("HARNESS_LLM_TOKEN", ""),
        ),
    )


def _bounded_sync_metadata(payload: dict[str, Any]) -> dict[str, Any]:
    """Clamp sync metadata so a hostile path cannot bloat a trace span."""
    revision = payload.get("revision")
    if not isinstance(revision, int):
        try:
            revision = int(revision)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            revision = 0
    return {
        "op": str(payload.get("op", ""))[:16],
        "path": str(payload.get("path", ""))[:512],
        "revision": revision,
        "batch_id": str(payload.get("batch_id", ""))[:128],
    }


def _build_sync_trace_sink(
    service: Any, recorder: Any
) -> Any:
    """Record an applied edge sync as a ``SYNC_EVENT`` span.

    The gateway only calls this after a successful apply.  When the workspace
    has no open run there is nothing to attach the span to, so the sink is a
    no-op.  Any recorder failure is logged and swallowed: trace recording must
    never turn a successful sync into an error.
    """

    async def on_sync_applied(
        workspace_id: str, payload: dict[str, Any]
    ) -> None:
        try:
            trace_id = service.active_trace_for_workspace(workspace_id)
            if trace_id is None:
                return
            metadata = _bounded_sync_metadata(payload)
            async with recorder.span(
                trace_id, "SYNC_EVENT", "sync.apply", input=metadata
            ) as span:
                span.output = dict(metadata)
        except Exception:  # noqa: BLE001 - observability is best effort
            logger.warning(
                "failed to record SYNC_EVENT for workspace %s",
                workspace_id,
                exc_info=True,
            )

    return on_sync_applied


def create_production_app() -> FastAPI:
    engine_url = _required_env("HARNESS_ENGINE_URL")
    engine_token = _required_env("HARNESS_ENGINE_TOKEN")
    trace_root = _required_env("HARNESS_TRACE_ROOT")
    workspace_ops = EngineWorkspaceOps(engine_url, engine_token)
    recorder = _trace_recorder()
    lifecycle = RecorderTraceLifecycle(recorder, workspace_ops)
    service = HarnessControlService(
        build_runtime,
        lifecycle,
        trace_root=trace_root,
        workspace_ops=workspace_ops,
        replayer_factory=lambda resolved_root: _build_replayer(
            engine_url, engine_token, resolved_root
        ),
    )
    application = create_app(
        service, token=os.environ.get("HARNESS_CONTROL_TOKEN", "")
    )

    # Serve the edge sync WebSocket from the same process as the control API.
    # Toxiproxy forwards 8666 -> this app's 8100 port, so the edge daemon never
    # needs a separate gateway deployment (spec §10.4).
    sync_store = SyncStore(_required_env("HARNESS_SYNC_DB"))
    on_sync_applied = _build_sync_trace_sink(service, recorder)
    sync_router = create_sync_router(
        store=sync_store,
        engine=EngineClient(engine_url, engine_token),
        workspaces_root=os.environ.get("HARNESS_WORKSPACES_ROOT"),
        token=os.environ.get("HARNESS_SYNC_TOKEN"),
        on_applied=on_sync_applied,
    )
    application.include_router(sync_router)
    application.state.sync_store = sync_store
    application.state.sync_gateway = sync_router.sync_gateway  # type: ignore[attr-defined]
    application.state.connections = sync_router.sync_connections  # type: ignore[attr-defined]
    application.state.sync_token = sync_router.sync_token  # type: ignore[attr-defined]
    application.state.sync_on_applied = on_sync_applied
    return application


def _initial_app() -> FastAPI | None:
    if not os.environ.get("HARNESS_ENGINE_URL"):
        return None
    try:
        return create_production_app()
    except Exception:
        logger.exception(
            "failed to build production control-plane app at import"
        )
        return None


app = _initial_app()


__all__ = [
    "HttpLLM",
    "RecorderTraceLifecycle",
    "app",
    "build_runtime",
    "create_production_app",
]
