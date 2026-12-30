"""Offline trajectory replay (spec §9.3).

``DETERMINISTIC_MOCK`` re-runs the real runtime against the recorded trace:

* tool calls are served from a recorded index keyed by
  ``(tool_call_seq, tool_name, args_hash)``; a miss raises
  ``HarnessError("replay_tool_output_missing")`` and never fabricates output;
* mock replay uses an in-memory :class:`_ReadOnlyReplayWorkspace` and never
  calls the live ``snapshotter_factory``.  An optional explicit
  ``mock_snapshotter_factory`` is audited once for ``mutates_workspace=True``
  (refused with ``replay_workspace_not_isolated``) and otherwise discarded;
* LLM calls are replayed from the recorded ``LLM_CALL`` spans in order
  (``llm_mode="recorded"``) or delegated to ``llm_factory`` (``"live"``);
* the final state, final output, tool sequence and token total are compared
  against the trace.  Wall-clock fields are never compared.

``SANDBOX_LIVE`` replays on an isolated detached Git worktree created from
``manifest.initial_commit``.  The source workspace is never checked out,
rolled back or mutated; the temporary worktree is always removed afterwards.
When ``worktree_root`` is supplied the worktree lives at
``<worktree_root>/<trace_id>``, otherwise a unique temporary directory is used.
Live tools are the real registry (never fabricated), and the optional
``manifest.final_tree_hash`` is compared when present.

Traces whose tool arguments crossed the recorder artifact threshold store a
path-free normalized marker in ``args_hash``; recorded-LLM replay can therefore
still match the sanitized arguments, but it cannot reconstruct the original
large (possibly secret-bearing) string.  Prefer a live LLM for those traces
(especially in ``SANDBOX_LIVE``).

Runtime factory contract::

    runtime_factory(*, tools, llm, workspace=None) -> HarnessRuntime

The replayer always passes keyword arguments.  In mock mode ``workspace`` is a
read-only in-memory adapter so the runtime's ``current_head`` / checkpoint seam
keeps working without touching the live workspace; a factory that ignores it
must still accept the keyword.  In live mode ``workspace`` is the isolated
worktree adapter.  When ``live_tool_registry_factory`` is supplied it receives
the actual worktree path and is used for live tools; otherwise
``tool_registry`` must already be bound to that target by the caller.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import shutil
import tempfile
import time
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from runtime.models import HarnessError, LLMResponse, ToolResult

from .models import SpanRecord, normalize_artifacts
from .recorder import redact

logger = logging.getLogger(__name__)

_COST_KEYS = ("cost", "total_cost", "cost_usd")


class ReplayMode(str, Enum):
    DETERMINISTIC_MOCK = "DETERMINISTIC_MOCK"
    SANDBOX_LIVE = "SANDBOX_LIVE"


# Explicit supported (mode, llm_mode) matrix.  Mock replay can reuse recorded
# LLM responses or drive a live LLM against recorded tool outputs; live replay
# supports both as well.  Any future mode must declare its supported LLM modes
# here and unknown combinations fail typed instead of running silently.
_SUPPORTED_LLM_MODES: dict[ReplayMode, frozenset[str]] = {
    ReplayMode.DETERMINISTIC_MOCK: frozenset({"recorded", "live"}),
    ReplayMode.SANDBOX_LIVE: frozenset({"recorded", "live"}),
}


class ReplayResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trace_id: str
    mode: ReplayMode
    status: Literal["ok", "mismatch", "error"]
    final_state: str
    final_workspace_commit: str | None = None
    tool_calls: int = 0
    tool_errors: int = 0
    total_tokens: int = 0
    total_cost: float | None = None
    duration_ms: int = 0
    recovery_ms: int = 0
    mismatches: list[dict] = Field(default_factory=list)


class _TraceManifest(BaseModel):
    """§9.1 manifest fields needed for replay; extra keys are tolerated."""

    model_config = ConfigDict(extra="allow")

    trace_id: str
    run_id: str
    workspace_id: str
    initial_commit: str
    final_commit: str | None = None
    final_tree_hash: str | None = None
    status: str
    omni_version: str
    dropped_spans: int = Field(default=0, ge=0)
    spans_sha256: str | None = None


_SUPPORTED_OMNI_VERSIONS = frozenset({"0.1.0"})


def _validate_manifest_integrity(
    manifest: _TraceManifest, trace_id: str
) -> None:
    if manifest.omni_version not in _SUPPORTED_OMNI_VERSIONS:
        raise HarnessError(
            "replay_manifest_unsupported_version",
            f"trace {trace_id} omni_version "
            f"{manifest.omni_version!r} is not supported",
            detail={
                "omni_version": manifest.omni_version,
                "supported": sorted(_SUPPORTED_OMNI_VERSIONS),
            },
        )
    if manifest.dropped_spans > 0:
        raise HarnessError(
            "replay_trace_incomplete",
            f"trace {trace_id} dropped {manifest.dropped_spans} span(s)",
            detail={
                "trace_id": trace_id,
                "dropped_spans": manifest.dropped_spans,
            },
        )


def _verify_spans_hash(
    directory: Path, manifest: _TraceManifest, spans_bytes: bytes
) -> None:
    if manifest.spans_sha256 is None:
        return
    actual = hashlib.sha256(spans_bytes).hexdigest()
    if actual != manifest.spans_sha256.lower():
        raise HarnessError(
            "replay_trace_integrity",
            f"trace {manifest.trace_id} spans.jsonl hash mismatch",
            detail={
                "trace_id": manifest.trace_id,
                "expected": manifest.spans_sha256,
                "actual": actual,
            },
        )


def _validate_commit_graph(
    manifest: _TraceManifest, git: Callable[..., Any]
) -> None:
    """Require initial_commit to exist and final_commit to descend from it."""
    initial = manifest.initial_commit
    probe = git(
        "rev-parse", "--verify", "--quiet", f"{initial}^{{commit}}",
        check=False,
    )
    if getattr(probe, "returncode", 1) != 0:
        raise HarnessError(
            "replay_worktree_failed",
            f"initial_commit {initial} does not exist",
            detail={"initial_commit": initial},
        )
    if manifest.final_commit is None:
        return
    final = manifest.final_commit
    probe = git(
        "rev-parse", "--verify", "--quiet", f"{final}^{{commit}}",
        check=False,
    )
    if getattr(probe, "returncode", 1) != 0:
        raise HarnessError(
            "replay_worktree_failed",
            f"final_commit {final} does not exist",
            detail={"final_commit": final},
        )
    ancestry = git(
        "merge-base", "--is-ancestor", initial, final, check=False
    )
    if getattr(ancestry, "returncode", 1) != 0:
        raise HarnessError(
            "replay_worktree_failed",
            f"final_commit {final} is not a descendant of "
            f"initial_commit {initial}",
            detail={
                "initial_commit": initial,
                "final_commit": final,
            },
        )


def _canonical_args(args: Any) -> str:
    return json.dumps(
        args if args is not None else {},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def _args_hash(args: Any) -> str:
    return hashlib.sha256(_canonical_args(args).encode("utf-8")).hexdigest()


def _usage_total(usage: Any) -> int:
    if not isinstance(usage, dict):
        return 0
    total = usage.get("total_tokens")
    if total is None:
        total = int(usage.get("input_tokens") or 0) + int(
            usage.get("output_tokens") or 0
        )
    return int(total or 0)


def _usage_cost(usage: Any) -> float | None:
    if not isinstance(usage, dict):
        return None
    for key in _COST_KEYS:
        value = usage.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return None


def _usages_cost(usages: list[dict]) -> float | None:
    """Sum live usage costs; any token-bearing usage without cost -> None."""
    total = 0.0
    saw_token_usage = False
    for usage in usages:
        cost = _usage_cost(usage)
        if _usage_total(usage) > 0:
            saw_token_usage = True
            if cost is None:
                return None
            total += cost
        elif cost is not None:
            total += cost
    return total if saw_token_usage else None


async def _invoke(fn: Callable[..., Any], *args: Any) -> Any:
    """Call a sync or async seam without knowing which one it is."""
    if inspect.iscoroutinefunction(fn):
        return await fn(*args)
    value = fn(*args)
    if inspect.isawaitable(value):
        return await value
    return value


def _validate_trace_id(trace_id: str) -> str:
    """Require ``trace_id`` to be exactly one safe path component."""
    if not isinstance(trace_id, str) or not trace_id:
        raise HarnessError(
            "replay_trace_invalid", "trace_id must be a non-empty string"
        )
    if trace_id in (".", ".."):
        raise HarnessError(
            "replay_trace_invalid", f"invalid trace_id: {trace_id!r}"
        )
    if "/" in trace_id or "\\" in trace_id:
        raise HarnessError(
            "replay_trace_invalid",
            f"trace_id must not contain path separators: {trace_id!r}",
        )
    if Path(trace_id).is_absolute() or Path(trace_id).name != trace_id:
        raise HarnessError(
            "replay_trace_invalid",
            f"trace_id must be one relative path component: {trace_id!r}",
        )
    return trace_id


def _load_trace(
    trace_root: Path, trace_id: str
) -> tuple[_TraceManifest, list[SpanRecord]]:
    _validate_trace_id(trace_id)
    root = Path(trace_root).resolve()
    directory = Path(trace_root) / trace_id
    try:
        resolved = directory.resolve()
    except OSError as exc:
        raise HarnessError(
            "replay_trace_invalid",
            f"trace directory cannot be resolved: {exc}",
        ) from exc
    if resolved.parent != root:
        raise HarnessError(
            "replay_trace_invalid",
            f"trace directory escapes trace_root: {resolved}",
            detail={"trace_root": str(root), "trace_dir": str(resolved)},
        )
    directory = resolved
    try:
        raw_manifest = json.loads(
            (directory / "manifest.json").read_text(encoding="utf-8")
        )
    except FileNotFoundError as exc:
        raise HarnessError(
            "replay_manifest_missing",
            f"trace {trace_id} has no manifest.json",
        ) from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise HarnessError(
            "replay_manifest_invalid",
            f"trace {trace_id} manifest is unreadable: {exc}",
        ) from exc
    try:
        manifest = _TraceManifest.model_validate(raw_manifest)
    except ValidationError as exc:
        raise HarnessError(
            "replay_manifest_invalid",
            f"trace {trace_id} manifest failed validation",
            detail={"errors": exc.errors()},
        ) from exc
    if manifest.trace_id != trace_id:
        raise HarnessError(
            "replay_manifest_invalid",
            f"manifest trace_id {manifest.trace_id!r} != {trace_id!r}",
        )
    _validate_manifest_integrity(manifest, trace_id)

    spans_path = directory / "spans.jsonl"
    try:
        spans_bytes = spans_path.read_bytes()
    except FileNotFoundError as exc:
        raise HarnessError(
            "replay_spans_missing",
            f"trace {trace_id} has no spans.jsonl",
        ) from exc
    _verify_spans_hash(directory, manifest, spans_bytes)
    text = spans_bytes.decode("utf-8")
    spans: list[SpanRecord] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            span = SpanRecord.model_validate(json.loads(line))
        except (json.JSONDecodeError, ValidationError) as exc:
            raise HarnessError(
                "replay_span_invalid",
                f"trace {trace_id} spans.jsonl line {line_number} is invalid",
                detail={"line": line_number},
            ) from exc
        if span.trace_id != trace_id:
            raise HarnessError(
                "replay_span_invalid",
                f"span {span.span_id} belongs to {span.trace_id!r}",
                detail={"line": line_number},
            )
        spans.append(span)
    return manifest, spans


def _tool_index(
    spans: list[SpanRecord],
) -> dict[tuple[int, str, str], dict]:
    index: dict[tuple[int, str, str], dict] = {}
    ordinal = 0
    for span in spans:
        if span.type != "TOOL_EXEC":
            continue
        # Interrupted/failed attempts are not replayable outputs.  A successful
        # span without an ordinal, or with an ordinal but no output, is a
        # corrupt trace and must fail loudly.
        if span.status != "ok":
            continue
        attributes = span.attributes or {}
        seq = attributes.get("tool_call_seq")
        digest = attributes.get("args_hash")
        if not isinstance(seq, int) or isinstance(seq, bool):
            raise HarnessError(
                "replay_span_invalid",
                f"TOOL_EXEC span {span.span_id} has no integer tool_call_seq",
                detail={"span_id": span.span_id},
            )
        if not isinstance(digest, str) or not digest:
            raise HarnessError(
                "replay_span_invalid",
                f"TOOL_EXEC span {span.span_id} has no args_hash",
                detail={"span_id": span.span_id},
            )
        # Replay consumes calls in its own 1..N order.  Renumbering keeps that
        # contract when a rewind trajectory drops pre-interrupt attempts whose
        # recorded ordinals were global to the whole trace.
        ordinal += 1
        key = (ordinal, span.name, digest)
        if key in index:
            raise HarnessError(
                "replay_trace_invalid",
                f"duplicate recorded tool output for {key}",
            )
        if span.output is None:
            raise HarnessError(
                "replay_span_invalid",
                f"TOOL_EXEC span {span.span_id} has no output",
                detail={"span_id": span.span_id},
            )
        try:
            ToolResult.model_validate(span.output)
        except ValidationError as exc:
            raise HarnessError(
                "replay_span_invalid",
                f"TOOL_EXEC span {span.span_id} output is not a ToolResult",
                detail={
                    "span_id": span.span_id,
                    "errors": exc.errors(),
                },
            ) from exc
        index[key] = span.output
    return index


def _span_step_id(span: SpanRecord) -> str | None:
    attributes = span.attributes or {}
    value = attributes.get("step_id")
    if isinstance(value, str) and value:
        return value
    payload = span.input or {}
    value = payload.get("step_id")
    return value if isinstance(value, str) and value else None


def _final_replay_spans(spans: list[SpanRecord]) -> list[SpanRecord]:
    """Collapse a rewind branch to its final successful trajectory.

    A ``REWIND_AND_BRANCH`` interrupt leaves two attempts in one trace: the
    interrupted prefix and the post-rewind re-execution.  The final trajectory
    is the prefix *before* the pre-rewind plan that produced the target tool,
    followed by the entire post-interrupt branch.  The post branch starts at the
    replayed plan, not at the target tool, so a re-plan that changes the tool
    id/arguments is replayed as it actually happened.  Older rewinds inside the
    prefix are collapsed recursively.

    A trace that claims a rewind but cannot expose both a target tool and a
    post-rewind plan/tool cannot be reconstructed safely; fail typed instead of
    replaying both branches.
    """
    rewinds = [
        span
        for span in spans
        if span.type == "INTERRUPT"
        and (span.input or {}).get("action") == "rewind_and_branch"
    ]
    if not rewinds:
        return list(spans)
    interrupt = max(rewinds, key=lambda span: span.start_time)
    payload = interrupt.input or {}
    target = payload.get("rewound_to_step_id") or payload.get("target_step_id")
    if not isinstance(target, str) or not target:
        raise HarnessError(
            "replay_trace_invalid",
            "rewind interrupt has no target step id",
            detail={"span_id": interrupt.span_id},
        )

    prefix = [span for span in spans if span.start_time < interrupt.start_time]
    post = [span for span in spans if span.start_time >= interrupt.end_time]

    # Last occurrence wins: after a second rewind the live branch is the most
    # recent execution, not the first one with this step id.
    target_index = next(
        (
            index
            for index in range(len(prefix) - 1, -1, -1)
            if prefix[index].type == "TOOL_EXEC"
            and _span_step_id(prefix[index]) == target
        ),
        None,
    )
    if target_index is None:
        raise HarnessError(
            "replay_trace_invalid",
            f"rewind target {target!r} has no pre-interrupt tool span",
            detail={"span_id": interrupt.span_id},
        )
    target_tool = prefix[target_index]

    plan_index = None
    if target_tool.parent_span_id:
        plan_index = next(
            (
                index
                for index, span in enumerate(prefix)
                if span.type == "LLM_CALL"
                and span.span_id == target_tool.parent_span_id
            ),
            None,
        )
    if plan_index is None:
        plan_index = next(
            (
                index
                for index in range(target_index - 1, -1, -1)
                if prefix[index].type == "LLM_CALL"
            ),
            None,
        )
    if plan_index is None:
        raise HarnessError(
            "replay_trace_invalid",
            f"rewind target {target!r} has no planning span",
            detail={"span_id": interrupt.span_id},
        )

    head = _final_replay_spans(prefix[:plan_index])
    combined = head + post
    post_has_work = any(
        span.type in ("LLM_CALL", "TOOL_EXEC") for span in post
    )
    if (
        not post_has_work
        or not any(span.type == "LLM_CALL" for span in combined)
        or not any(span.type == "TOOL_EXEC" for span in combined)
    ):
        raise HarnessError(
            "replay_trace_invalid",
            "rewind trajectory has no replayed plan and tool execution",
            detail={"span_id": interrupt.span_id},
        )
    return [
        span for span in combined if span.type in ("LLM_CALL", "TOOL_EXEC")
    ]


def _recorded_llm_responses(spans: list[SpanRecord]) -> list[LLMResponse]:
    responses: list[LLMResponse] = []
    for span in spans:
        if span.type != "LLM_CALL" or span.status != "ok":
            continue
        output = span.output
        if not isinstance(output, dict) or (
            "content" not in output and "tool_calls" not in output
        ):
            raise HarnessError(
                "replay_llm_output_missing",
                f"LLM_CALL span {span.span_id} has no recorded output",
                detail={"span_id": span.span_id},
            )
        usage = output.get("usage")
        responses.append(
            LLMResponse(
                content=output.get("content"),
                tool_calls=list(output.get("tool_calls") or []),
                usage=dict(usage) if isinstance(usage, dict) else {},
                model=str(output.get("model") or ""),
                raw=output.get("raw") if isinstance(output.get("raw"), dict) else None,
            )
        )
    return responses


def _recorded_tokens(spans: list[SpanRecord]) -> int:
    total = 0
    for span in spans:
        if span.type != "LLM_CALL" or span.status != "ok":
            continue
        usage = span.token_usage
        if not isinstance(usage, dict):
            usage = (span.output or {}).get("usage")
        total += _usage_total(usage)
    return total


def _recorded_cost(spans: list[SpanRecord]) -> float | None:
    """Sum recorded costs only when every token-bearing usage carries one.

    A partially known cost is never reported as a total: if any recorded LLM
    usage that consumed tokens has no cost field, the result is ``None``
    (spec §9.4: missing cost is null, never estimated).
    """
    total = 0.0
    saw_token_usage = False
    for span in spans:
        if span.type != "LLM_CALL" or span.status != "ok":
            continue
        usage = span.token_usage
        if not isinstance(usage, dict):
            usage = (span.output or {}).get("usage")
        cost = _usage_cost(usage)
        if _usage_total(usage) > 0:
            saw_token_usage = True
            if cost is None:
                return None
            total += cost
        elif cost is not None:
            total += cost
    return total if saw_token_usage else None


def _recorded_final_output(spans: list[SpanRecord]) -> Any:
    final: Any = None
    for span in spans:
        if span.type != "LLM_CALL" or span.status != "ok":
            continue
        output = span.output or {}
        if not output.get("tool_calls"):
            final = output.get("content")
    return final


def _recorded_tool_errors(index: dict[tuple[int, str, str], dict]) -> int:
    return sum(
        1
        for output in index.values()
        if not ToolResult.model_validate(output).ok
    )


class RecordedTools:
    """Proxy registry serving recorded TOOL_EXEC outputs by trace ordinal."""

    def __init__(
        self,
        registry: Any,
        index: dict[tuple[int, str, str], dict],
    ) -> None:
        self.registry = registry
        self.index = index
        self.seq = 0
        # Public-observable replay sequence, compared against the trace.
        self.calls: list[tuple[int, str, str]] = []
        self.tool_errors = 0

    async def list_tools(self, agent_tools=None):
        lister = getattr(self.registry, "list_tools", None)
        if not callable(lister):
            return []
        return list(await _invoke(lister, agent_tools) or [])

    async def execute(self, name: str, args: dict, ctx):
        self.seq += 1
        # Recording persists args_hash after redaction and artifact
        # normalization; the lookup must use the same representation.
        digest = _args_hash(normalize_artifacts(redact(args)))
        key = (self.seq, name, digest)
        recorded = self.index.get(key)
        if recorded is None:
            raise HarnessError(
                "replay_tool_output_missing",
                f"no recorded output for tool_call_seq={self.seq} "
                f"name={name}",
                detail={
                    "tool_call_seq": self.seq,
                    "tool_name": name,
                    "args_hash": key[2],
                },
            )
        # Never delegate to the base registry: replay must not repeat a side
        # effect.  The recorded output is the only source of truth.
        result = ToolResult.model_validate(recorded)
        self.calls.append(key)
        if not result.ok:
            self.tool_errors += 1
        return result


class RecordedLLM:
    """Replay recorded LLM_CALL responses in trace order."""

    def __init__(self, responses: list[LLMResponse]) -> None:
        self.responses = list(responses)
        self.position = 0

    async def complete(self, messages, tools, *, run_id: str, step_id: str):
        if self.position >= len(self.responses):
            raise HarnessError(
                "replay_llm_output_missing",
                f"no recorded LLM output for call {self.position + 1}",
                detail={"step_id": step_id, "run_id": run_id},
            )
        response = self.responses[self.position]
        self.position += 1
        return response


class _LiveTools:
    """Forward to the real registry while tracking the replay sequence."""

    def __init__(self, registry: Any) -> None:
        self.registry = registry
        self.seq = 0
        self.calls: list[tuple[int, str, str]] = []
        self.tool_errors = 0

    async def list_tools(self, agent_tools=None):
        lister = getattr(self.registry, "list_tools", None)
        if not callable(lister):
            return []
        return list(await _invoke(lister, agent_tools) or [])

    async def execute(self, name: str, args: dict, ctx):
        self.seq += 1
        digest = _args_hash(normalize_artifacts(redact(args)))
        self.calls.append((self.seq, name, digest))
        # Real side effect: never fabricate a result here.  A raised tool is
        # still a tool error for replay comparison purposes.
        try:
            result = await _invoke(self.registry.execute, name, args, ctx)
        except BaseException:
            self.tool_errors += 1
            raise
        if isinstance(result, dict):
            ok = bool(result.get("ok", True))
        else:
            ok = bool(getattr(result, "ok", True))
        if not ok:
            self.tool_errors += 1
        return result


class _MeteredLLM:
    """Wrap a live LLM and collect the actual usage returned per call."""

    def __init__(self, llm: Any) -> None:
        self.llm = llm
        self.usages: list[dict] = []

    async def complete(self, messages, tools, *, run_id: str, step_id: str):
        result = self.llm.complete(
            messages, tools, run_id=run_id, step_id=step_id
        )
        if inspect.isawaitable(result):
            result = await result
        usage = getattr(result, "usage", None)
        self.usages.append(usage if isinstance(usage, dict) else {})
        return result


class _LiveWorktreeWorkspace:
    """Runtime workspace seam backed by a detached Git worktree."""

    def __init__(self, snapshotter: Any, target: Path) -> None:
        self.snapshotter = snapshotter
        self.target = Path(target)

    def current_head(self) -> str:
        return self.snapshotter.git(
            "rev-parse", "HEAD", cwd=self.target
        ).stdout.strip()

    def create_checkpoint(self, step_id: str, metadata: dict | None = None):
        with self.snapshotter.lock:
            status = self.snapshotter.git(
                "status", "--porcelain", cwd=self.target
            ).stdout.strip()
            if not status:
                return SimpleNamespace(
                    step_id=step_id,
                    commit_hash=self.current_head(),
                    metadata=metadata or {},
                    noop=True,
                )
            self.snapshotter.git("add", "-A", cwd=self.target)
            self.snapshotter.git(
                "commit",
                "-m",
                f"checkpoint:{step_id}",
                cwd=self.target,
            )
            return SimpleNamespace(
                step_id=step_id,
                commit_hash=self.current_head(),
                metadata=metadata or {},
                noop=False,
            )

    def commit_remaining(self) -> str:
        return self.create_checkpoint("replay-final").commit_hash

    def current_tree(self) -> str:
        return self.snapshotter.git(
            "rev-parse", "HEAD^{tree}", cwd=self.target
        ).stdout.strip()


class _ReadOnlyReplayWorkspace:
    """In-memory workspace seam for mock replay.

    Mock replay must never restore, reset, clean or commit the live workspace,
    so this adapter implements the runtime's workspace protocol as no-ops and
    holds no real snapshotter.  ``rollback_to`` is accepted once for replay
    initialization at ``initial_commit``; every later call is refused, even
    with the same commit, so a runtime rewind cannot silently mutate anything.
    """

    mutates_workspace = False

    def __init__(self, initial_commit: str) -> None:
        self.initial_commit = initial_commit
        self._initialized = False

    def init(self) -> None:
        return None

    def current_head(self) -> str:
        return self.initial_commit

    def create_checkpoint(self, step_id: str, metadata: dict | None = None):
        return SimpleNamespace(
            step_id=step_id,
            commit_hash=self.initial_commit,
            metadata=metadata or {},
            noop=True,
        )

    def rollback_to_step(self, step_id: str) -> None:
        return None

    def rollback_to(self, target: str) -> None:
        if target != self.initial_commit:
            raise HarnessError(
                "replay_workspace_not_isolated",
                f"mock replay cannot roll back to {target!r}",
                detail={
                    "target": target,
                    "initial_commit": self.initial_commit,
                },
            )
        if self._initialized:
            raise HarnessError(
                "replay_workspace_not_isolated",
                "mock replay rollback is only allowed during initialization",
                detail={"target": target},
            )
        self._initialized = True

    def create_branch(self, name: str, commit: str) -> str:
        return commit

    def has_checkpoint(self, step_id: str) -> bool:
        return True


class TrajectoryReplayer:
    def __init__(
        self,
        *,
        trace_root: Path,
        runtime_factory: Callable[..., Any],
        tool_registry: Any,
        sandbox_manager: Any,
        snapshotter_factory: Callable[[str], Any],
        llm_factory: Callable[[], Any],
        worktree_root: Path | None = None,
        live_tool_registry_factory: Callable[[Path], Any] | None = None,
        mock_snapshotter_factory: Callable[[str], Any] | None = None,
        commit_validator: Callable[[_TraceManifest], Any] | None = None,
    ) -> None:
        self.trace_root = Path(trace_root).resolve()
        self.runtime_factory = runtime_factory
        self.tool_registry = tool_registry
        self.sandbox_manager = sandbox_manager
        self.snapshotter_factory = snapshotter_factory
        self.llm_factory = llm_factory
        self.worktree_root = (
            Path(worktree_root).expanduser().resolve()
            if worktree_root is not None
            else None
        )
        # When provided, live replay builds the real registry bound to the
        # actual worktree path.  Otherwise ``tool_registry`` must already be
        # bound to that target by the caller.
        self.live_tool_registry_factory = live_tool_registry_factory
        # Mock replay never calls ``snapshotter_factory``.  This optional seam
        # exists only so a caller can declare (and be refused for) a mock
        # workspace that would mutate real state.
        self.mock_snapshotter_factory = mock_snapshotter_factory
        # Optional Git validation seam for callers that have a repository even
        # in mock replay; SANDBOX_LIVE always validates against its snapshotter.
        self.commit_validator = commit_validator
        self._live_locks: dict[str, asyncio.Lock] = {}

    async def replay(
        self,
        trace_id: str,
        mode: ReplayMode,
        *,
        llm_mode: Literal["live", "recorded"] = "live",
        llm_label: str | None = None,
    ) -> ReplayResult:
        if mode not in (
            ReplayMode.DETERMINISTIC_MOCK,
            ReplayMode.SANDBOX_LIVE,
        ):
            raise HarnessError(
                "replay_mode_not_implemented",
                f"unknown replay mode: {mode!r}",
            )
        if llm_mode not in ("live", "recorded"):
            raise HarnessError(
                "replay_llm_mode_invalid",
                f"unknown llm_mode: {llm_mode!r}",
            )
        supported_llm_modes = _SUPPORTED_LLM_MODES.get(mode, frozenset())
        if llm_mode not in supported_llm_modes:
            raise HarnessError(
                "replay_llm_mode_unsupported",
                f"llm_mode {llm_mode!r} is not supported for mode "
                f"{mode.value}",
                detail={
                    "mode": mode.value,
                    "llm_mode": llm_mode,
                    "supported": sorted(supported_llm_modes),
                },
            )

        started = time.monotonic()
        manifest, spans = _load_trace(self.trace_root, trace_id)
        if self.commit_validator is not None:
            await _invoke(self.commit_validator, manifest)
        if mode == ReplayMode.SANDBOX_LIVE:
            lock = self._live_locks.setdefault(trace_id, asyncio.Lock())
            async with lock:
                return await self._replay_live(
                    trace_id,
                    manifest,
                    spans,
                    llm_mode=llm_mode,
                    llm_label=llm_label,
                    started=started,
                )

        replay_spans = _final_replay_spans(spans)
        index = _tool_index(replay_spans)
        expected_sequence = sorted(index.keys())
        expected_tool_errors = _recorded_tool_errors(index)
        expected_tokens = _recorded_tokens(replay_spans)
        expected_output = _recorded_final_output(replay_spans)
        live_llm = llm_mode == "live"

        tools = RecordedTools(self.tool_registry, index)
        meter: _MeteredLLM | None = None
        if live_llm:
            meter = _MeteredLLM(self._make_live_llm(llm_label))
            llm = meter
            total_cost: float | None = None
        else:
            llm = RecordedLLM(_recorded_llm_responses(replay_spans))
            total_cost = _recorded_cost(replay_spans)

        # recovery_ms is the replay preparation time: auditing any explicit
        # mock factory and building the read-only workspace adapter, excluding
        # task execution.  The live snapshotter_factory is never called here.
        restore_started = time.monotonic()
        if self.mock_snapshotter_factory is not None:
            candidate = self.mock_snapshotter_factory(manifest.workspace_id)
            if getattr(candidate, "mutates_workspace", False):
                raise HarnessError(
                    "replay_workspace_not_isolated",
                    "mock replay factory mutates the live workspace",
                )
        workspace = _ReadOnlyReplayWorkspace(manifest.initial_commit)
        await _invoke(workspace.init)
        await _invoke(workspace.rollback_to, manifest.initial_commit)
        recovery_ms = max(
            0, int((time.monotonic() - restore_started) * 1000)
        )

        runtime = self.runtime_factory(
            tools=tools, llm=llm, workspace=workspace
        )
        run_result = await runtime.start(
            {
                "goal": f"replay:{trace_id}",
                "workspace_id": manifest.workspace_id,
            }
        )

        if run_result.error_code == "replay_tool_output_missing":
            raise HarnessError(
                "replay_tool_output_missing",
                "recorded tool output is missing during replay",
                detail={"trace_id": trace_id},
            )
        if run_result.error_code == "replay_llm_output_missing":
            raise HarnessError(
                "replay_llm_output_missing",
                "recorded LLM output is missing during replay",
                detail={"trace_id": trace_id},
            )

        if meter is not None:
            total_cost = _usages_cost(meter.usages)

        mismatches: list[dict] = []
        actual_state = run_result.status.value
        if actual_state != manifest.status:
            mismatches.append(
                {
                    "field": "final_state",
                    "expected": manifest.status,
                    "actual": actual_state,
                }
            )
        if not live_llm:
            if run_result.final_output != expected_output:
                mismatches.append(
                    {
                        "field": "final_output",
                        "expected": expected_output,
                        "actual": run_result.final_output,
                    }
                )
        observed_sequence = list(tools.calls)
        if observed_sequence != expected_sequence:
            mismatches.append(
                {
                    "field": "tool_sequence",
                    "expected": [
                        list(key) for key in expected_sequence
                    ],
                    "actual": [list(key) for key in observed_sequence],
                }
            )
        if not live_llm and run_result.total_tokens != expected_tokens:
            mismatches.append(
                {
                    "field": "total_tokens",
                    "expected": expected_tokens,
                    "actual": run_result.total_tokens,
                }
            )
        if tools.tool_errors != expected_tool_errors:
            mismatches.append(
                {
                    "field": "tool_errors",
                    "expected": expected_tool_errors,
                    "actual": tools.tool_errors,
                }
            )

        final_commit = None
        head = getattr(workspace, "current_head", None)
        if callable(head):
            try:
                value = await _invoke(head)
                final_commit = value if isinstance(value, str) else None
            except Exception as exc:  # metadata only, never fail the replay
                logger.warning(
                    "replay: final workspace HEAD lookup failed: %s", exc
                )
        if final_commit is None:
            mismatches.append(
                {
                    "field": "final_workspace_commit",
                    "expected": "non-null",
                    "actual": None,
                }
            )

        # A FAILED runtime is always an error replay, even if the recorded
        # trace also ended FAILED: live/mock replay does not certify a failed
        # run as successful.
        if run_result.status.value == "FAILED":
            status: Literal["ok", "mismatch", "error"] = "error"
            mismatches.append(
                {
                    "field": "run_error",
                    "error_code": run_result.error_code,
                }
            )
        elif mismatches:
            status = "mismatch"
        else:
            status = "ok"

        return ReplayResult(
            trace_id=trace_id,
            mode=mode,
            status=status,
            final_state=actual_state,
            final_workspace_commit=final_commit,
            tool_calls=run_result.tool_calls,
            tool_errors=tools.tool_errors,
            total_tokens=run_result.total_tokens,
            total_cost=total_cost,
            duration_ms=max(
                0, int((time.monotonic() - started) * 1000)
            ),
            recovery_ms=recovery_ms,
            mismatches=mismatches,
        )

    # -- SANDBOX_LIVE ------------------------------------------------------

    def _make_live_llm(self, llm_label: str | None) -> Any:
        """Resolve a live LLM, passing the label only when accepted."""
        factory = self.llm_factory
        try:
            signature = inspect.signature(factory)
        except (TypeError, ValueError):
            return factory()
        if llm_label is None:
            # Preserve each factory's own default; never forward ``None`` as
            # an explicit argument.
            return factory()
        parameters = list(signature.parameters.values())
        accepts_positional = any(
            parameter.kind
            in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.VAR_POSITIONAL,
            )
            for parameter in parameters
        )
        if accepts_positional:
            return factory(llm_label)
        accepts_label_keyword = any(
            (
                parameter.kind is inspect.Parameter.KEYWORD_ONLY
                and parameter.name == "label"
            )
            or parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters
        )
        if accepts_label_keyword:
            return factory(label=llm_label)
        return factory()

    def _live_target(
        self, trace_id: str, snapshotter: Any
    ) -> tuple[Path, Path | None, Path]:
        _validate_trace_id(trace_id)
        if self.worktree_root is not None:
            root = self.worktree_root
            try:
                root.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise HarnessError(
                    "replay_worktree_failed",
                    f"cannot create worktree_root {root}: {exc}",
                ) from exc
            target = root / trace_id
            allowed_root = root
            try:
                resolved = target.resolve()
            except OSError as exc:
                raise HarnessError(
                    "replay_worktree_failed",
                    f"cannot resolve replay target {target}: {exc}",
                ) from exc
            if resolved.parent != root:
                raise HarnessError(
                    "replay_worktree_failed",
                    f"replay target escapes worktree_root: {resolved}",
                    detail={"worktree_root": str(root), "target": str(resolved)},
                )
        else:
            temp_root = Path(
                tempfile.mkdtemp(prefix=f"omniharness-replay-{trace_id}-")
            )
            allowed_root = temp_root.resolve()
            target = temp_root / "worktree"
            resolved = target.resolve()
            if resolved.parent != allowed_root:
                raise HarnessError(
                    "replay_worktree_failed",
                    f"temporary replay target escapes its root: {resolved}",
                )

        source = getattr(snapshotter, "workspace_dir", None)
        if source is not None:
            try:
                source_root = Path(source).resolve()
                resolved.relative_to(source_root)
            except ValueError:
                pass
            except OSError as exc:
                raise HarnessError(
                    "replay_worktree_failed",
                    f"cannot resolve source workspace {source}: {exc}",
                ) from exc
            else:
                raise HarnessError(
                    "replay_worktree_failed",
                    f"replay target is inside the source workspace: {resolved}",
                    detail={
                        "source": str(source_root),
                        "target": str(resolved),
                    },
                )
        return target, (None if self.worktree_root is not None else temp_root), allowed_root

    @staticmethod
    def _registered_worktrees(snapshotter: Any) -> set[Path]:
        completed = snapshotter.git("worktree", "list", "--porcelain")
        registered: set[Path] = set()
        for line in (completed.stdout or "").splitlines():
            if not line.startswith("worktree "):
                continue
            value = line[len("worktree ") :].strip()
            if not value:
                continue
            try:
                registered.add(Path(value).resolve())
            except OSError:
                registered.add(Path(value))
        return registered

    @classmethod
    def _remove_worktree(
        cls,
        snapshotter: Any,
        target: Path,
        *,
        added: bool,
        allowed_root: Path | None,
    ) -> None:
        """Remove a registered worktree; rmtree only a target we created."""
        try:
            registered = cls._registered_worktrees(snapshotter)
        except Exception as exc:
            logger.warning(
                "replay: git worktree list failed during cleanup: %s", exc
            )
            registered = set()
        try:
            resolved_target = target.resolve()
        except OSError:
            resolved_target = target
        if resolved_target in registered:
            try:
                snapshotter.git(
                    "worktree",
                    "remove",
                    "--force",
                    str(target),
                    check=False,
                )
            except Exception as exc:
                logger.warning(
                    "replay: git worktree remove failed for %s: %s",
                    target,
                    exc,
                )
            try:
                snapshotter.git("worktree", "prune", check=False)
            except Exception as exc:
                logger.warning("replay: git worktree prune failed: %s", exc)

        if not added:
            return
        if target.is_symlink():
            # Never follow a symlink planted at the target: unlink only the
            # link itself.
            try:
                target.unlink()
            except OSError:
                pass
        elif target.exists():
            if allowed_root is None:
                return
            try:
                resolved = target.resolve()
            except OSError:
                return
            if resolved.parent != allowed_root:
                logger.warning(
                    "replay: refusing to delete out-of-root target %s", target
                )
                return
            shutil.rmtree(target, ignore_errors=True)
        try:
            snapshotter.git("worktree", "prune", check=False)
        except Exception:
            pass

    async def _replay_live(
        self,
        trace_id: str,
        manifest: _TraceManifest,
        spans: list[SpanRecord],
        *,
        llm_mode: Literal["live", "recorded"],
        llm_label: str | None,
        started: float,
    ) -> ReplayResult:
        # Validate the recorded tool index in both modes: a corrupt trace must
        # fail typed before any worktree is created.
        replay_spans = _final_replay_spans(spans)
        index = _tool_index(replay_spans)
        expected_sequence = sorted(index.keys())
        expected_tool_errors = _recorded_tool_errors(index)
        expected_tokens = _recorded_tokens(replay_spans)
        expected_output = _recorded_final_output(replay_spans)
        live_llm = llm_mode == "live"

        meter: _MeteredLLM | None = None
        if live_llm:
            meter = _MeteredLLM(self._make_live_llm(llm_label))
            llm = meter
            total_cost: float | None = None
        else:
            llm = RecordedLLM(_recorded_llm_responses(replay_spans))
            total_cost = _recorded_cost(replay_spans)

        snapshotter: Any = None
        target: Path | None = None
        temp_root: Path | None = None
        allowed_root: Path | None = None
        added = False
        try:
            try:
                snapshotter = self.snapshotter_factory(
                    manifest.workspace_id
                )
            except Exception as exc:
                raise HarnessError(
                    "replay_worktree_failed",
                    f"snapshotter_factory failed: {exc}",
                ) from exc

            init = getattr(snapshotter, "init", None)
            if callable(init):
                try:
                    await _invoke(init)
                except Exception as exc:
                    raise HarnessError(
                        "replay_worktree_failed",
                        f"snapshotter init failed: {exc}",
                    ) from exc
            git = getattr(snapshotter, "git", None)
            if not callable(git):
                raise HarnessError(
                    "replay_worktree_failed",
                    "snapshotter has no git() seam",
                )
            _validate_commit_graph(manifest, git)

            target, temp_root, allowed_root = self._live_target(
                trace_id, snapshotter
            )

            expected_tree = manifest.final_tree_hash
            if expected_tree is None and manifest.final_commit:
                try:
                    expected_tree = git(
                        "rev-parse", f"{manifest.final_commit}^{{tree}}"
                    ).stdout.strip()
                except Exception as exc:
                    raise HarnessError(
                        "replay_worktree_failed",
                        f"cannot resolve final_commit "
                        f"{manifest.final_commit}: {exc}",
                        detail={
                            "final_commit": manifest.final_commit,
                        },
                    ) from exc
                if not expected_tree:
                    raise HarnessError(
                        "replay_worktree_failed",
                        f"final_commit {manifest.final_commit} has no tree",
                    )

            # recovery_ms is the replay preparation time: stale worktree
            # removal plus detached `git worktree add` from initial_commit,
            # excluding task execution.
            recovery_started = time.monotonic()
            try:
                registered = self._registered_worktrees(snapshotter)
            except Exception as exc:
                raise HarnessError(
                    "replay_worktree_failed",
                    f"cannot list Git worktrees: {exc}",
                ) from exc

            try:
                resolved_target = target.resolve()
            except OSError:
                resolved_target = target
            if resolved_target in registered:
                # Registered stale worktree from an interrupted earlier run.
                self._remove_worktree(
                    snapshotter,
                    target,
                    added=False,
                    allowed_root=allowed_root,
                )
                try:
                    still_registered = (
                        target.resolve()
                        in self._registered_worktrees(snapshotter)
                    )
                except Exception:
                    still_registered = True
                if still_registered and (
                    target.is_symlink() or target.exists()
                ):
                    raise HarnessError(
                        "replay_worktree_target_exists",
                        f"registered worktree could not be removed: {target}",
                        detail={"target": str(target)},
                    )

            if target.is_symlink() or target.exists():
                # Unregistered pre-existing path: never delete it.
                raise HarnessError(
                    "replay_worktree_target_exists",
                    f"replay target already exists and is not a "
                    f"registered worktree: {target}",
                    detail={"target": str(target)},
                )

            try:
                # The target was verified absent above, so a partially created
                # directory from a failed add may be removed by cleanup.
                added = True
                await _invoke(
                    git,
                    "worktree",
                    "add",
                    "--detach",
                    str(target),
                    manifest.initial_commit,
                )
            except Exception as exc:
                raise HarnessError(
                    "replay_worktree_failed",
                    f"cannot create replay worktree at {target}: {exc}",
                    detail={
                        "target": str(target),
                        "initial_commit": manifest.initial_commit,
                    },
                ) from exc
            recovery_ms = max(
                0, int((time.monotonic() - recovery_started) * 1000)
            )

            registry = self.tool_registry
            if self.live_tool_registry_factory is not None:
                try:
                    registry = self.live_tool_registry_factory(target)
                except Exception as exc:
                    raise HarnessError(
                        "replay_worktree_failed",
                        f"live_tool_registry_factory failed: {exc}",
                    ) from exc
            tools = _LiveTools(registry)

            adapter = _LiveWorktreeWorkspace(snapshotter, target)
            runtime = self.runtime_factory(
                tools=tools, llm=llm, workspace=adapter
            )
            run_result = await runtime.start(
                {
                    "goal": f"replay:{trace_id}",
                    "workspace_id": manifest.workspace_id,
                }
            )

            if meter is not None:
                total_cost = _usages_cost(meter.usages)

            final_commit: str | None = None
            actual_tree: str | None = None
            try:
                final_commit = await _invoke(adapter.commit_remaining)
            except Exception as exc:
                logger.warning(
                    "replay: final worktree commit failed: %s", exc
                )
            try:
                actual_tree = await _invoke(adapter.current_tree)
            except Exception as exc:
                logger.warning(
                    "replay: final tree hash lookup failed: %s", exc
                )
            if final_commit is None:
                try:
                    value = await _invoke(adapter.current_head)
                    if isinstance(value, str):
                        final_commit = value
                except Exception:
                    pass

            mismatches: list[dict] = []
            actual_state = run_result.status.value
            if actual_state != manifest.status:
                mismatches.append(
                    {
                        "field": "final_state",
                        "expected": manifest.status,
                        "actual": actual_state,
                    }
                )
            if not live_llm:
                if run_result.final_output != expected_output:
                    mismatches.append(
                        {
                            "field": "final_output",
                            "expected": expected_output,
                            "actual": run_result.final_output,
                        }
                    )
                if run_result.total_tokens != expected_tokens:
                    mismatches.append(
                        {
                            "field": "total_tokens",
                            "expected": expected_tokens,
                            "actual": run_result.total_tokens,
                        }
                    )
            observed_sequence = list(tools.calls)
            if observed_sequence != expected_sequence:
                mismatches.append(
                    {
                        "field": "tool_sequence",
                        "expected": [
                            list(key) for key in expected_sequence
                        ],
                        "actual": [
                            list(key) for key in observed_sequence
                        ],
                    }
                )
            if tools.tool_errors != expected_tool_errors:
                mismatches.append(
                    {
                        "field": "tool_errors",
                        "expected": expected_tool_errors,
                        "actual": tools.tool_errors,
                    }
                )
            if expected_tree is not None and actual_tree != expected_tree:
                mismatches.append(
                    {
                        "field": "final_tree_hash",
                        "expected": expected_tree,
                        "actual": actual_tree,
                    }
                )
            if final_commit is None:
                mismatches.append(
                    {
                        "field": "final_workspace_commit",
                        "expected": "non-null",
                        "actual": None,
                    }
                )

            if run_result.status.value == "FAILED":
                status: Literal["ok", "mismatch", "error"] = "error"
                mismatches.append(
                    {
                        "field": "run_error",
                        "error_code": run_result.error_code,
                    }
                )
            elif mismatches:
                status = "mismatch"
            else:
                status = "ok"

            return ReplayResult(
                trace_id=trace_id,
                mode=ReplayMode.SANDBOX_LIVE,
                status=status,
                final_state=actual_state,
                final_workspace_commit=final_commit,
                tool_calls=run_result.tool_calls,
                tool_errors=tools.tool_errors,
                total_tokens=run_result.total_tokens,
                total_cost=total_cost,
                duration_ms=max(
                    0, int((time.monotonic() - started) * 1000)
                ),
                recovery_ms=recovery_ms,
                mismatches=mismatches,
            )
        finally:
            if snapshotter is not None and target is not None:
                self._remove_worktree(
                    snapshotter,
                    target,
                    added=added,
                    allowed_root=allowed_root,
                )
            if temp_root is not None:
                shutil.rmtree(temp_root, ignore_errors=True)
