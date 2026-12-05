"""Interrupt HTTP/model contract (spec §8.4, §8.8, §10.2).

The API tests use a runtime-boundary fake (never a mocked own class); the
controller tests use a real ``HarnessRuntime`` with LLM/tool/workspace boundary
fakes.  Synchronization uses events and bounded polling, no fixed sleeps.
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from runtime.barge_in import (
    DuplexInterruptController,
    InterruptMode,
    InterruptRequest,
)
from runtime.engine import HarnessRuntime
from runtime.interrupt_api import create_app
from runtime.models import LLMResponse, RunState, ToolSpec
from runtime.state_store import SQLiteStateStore
from tests.runtime.support import FakeTools, ScriptedLLM

ROUTE = "/api/v1/harness/runs/{run_id}/interrupt"

SIDE_EFFECT_SPECS = [
    ToolSpec(name="write", side_effect=True, idempotent=True)
]


class FakeRuntime:
    """Runtime boundary fake implementing only the interrupt route's seam."""

    def __init__(
        self,
        *,
        exists: bool = True,
        outcome: dict[str, Any] | None = None,
    ) -> None:
        self.exists = exists
        self.outcome = outcome or {
            "status": "applied",
            "mode": InterruptMode.APPEND_CONSTRAINT.value,
            "action": "append_constraint",
            "appended": True,
            "ignored_target_step_id": False,
        }

    async def run_exists(self, run_id: str) -> bool:
        return self.exists

    async def interrupt(self, run_id: str, request: InterruptRequest):
        assert isinstance(request, InterruptRequest)
        return dict(self.outcome)


def make_client(runtime) -> TestClient:
    return TestClient(create_app(runtime))


def valid_body(**overrides) -> dict[str, Any]:
    body: dict[str, Any] = {"instruction": "please continue"}
    body.update(overrides)
    return body


def test_rejects_unknown_interrupt_field() -> None:
    with pytest.raises(ValidationError):
        InterruptRequest(instruction="x", extra="nope")

    response = make_client(FakeRuntime()).post(
        ROUTE.format(run_id="run-1"),
        json=valid_body(extra="nope"),
    )

    assert response.status_code == 422


def test_transcript_confidence_bounds() -> None:
    client = make_client(FakeRuntime())
    for value in (1.1, -0.1):
        with pytest.raises(ValidationError):
            InterruptRequest(instruction="x", transcript_confidence=value)

        response = client.post(
            ROUTE.format(run_id="run-1"),
            json=valid_body(transcript_confidence=value),
        )
        assert response.status_code == 422

    for value in (0.0, 1.0):
        assert (
            InterruptRequest(
                instruction="x", transcript_confidence=value
            ).transcript_confidence
            == value
        )


def test_unknown_run_returns_404() -> None:
    response = make_client(FakeRuntime(exists=False)).post(
        ROUTE.format(run_id="missing-run"),
        json=valid_body(),
    )

    assert response.status_code == 404
    assert response.json()["code"] == "run_not_found"


@pytest.mark.asyncio
async def test_unknown_run_does_not_fabricate_events(
    store: SQLiteStateStore,
) -> None:
    runtime = HarnessRuntime(
        store=store,
        llm=ScriptedLLM([]),
        tools=FakeTools(),
        workspace=ContractWorkspace(),
        sandbox=None,
    )
    controller = DuplexInterruptController(runtime)

    outcome = await controller.interrupt(
        "never-created", InterruptRequest(instruction="hello")
    )

    assert outcome["status"] == "rejected"
    assert outcome["reason"] == "run_not_found"
    assert outcome["appended"] is False
    assert store.load_events("never-created") == []
    assert all(
        row["run_id"] != "never-created" for row in store.list_runs()
    )


def test_terminal_run_returns_structured_409() -> None:
    outcome = {
        "status": "rejected",
        "reason": "run_terminal",
        "mode": InterruptMode.APPEND_CONSTRAINT.value,
        "appended": False,
        "raced": False,
        "run_status": RunState.COMPLETED.value,
    }
    response = make_client(
        FakeRuntime(exists=True, outcome=outcome)
    ).post(
        ROUTE.format(run_id="run-done"),
        json=valid_body(),
    )

    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "run_terminal"
    assert body["data"]["status"] == "rejected"
    assert body["data"]["reason"] == "run_terminal"
    assert body["data"]["appended"] is False


def test_applied_outcome_is_returned_verbatim() -> None:
    outcome = {
        "status": "applied",
        "mode": InterruptMode.APPEND_CONSTRAINT.value,
        "action": "append_constraint",
        "appended": True,
        "ignored_target_step_id": True,
    }
    response = make_client(
        FakeRuntime(exists=True, outcome=outcome)
    ).post(
        ROUTE.format(run_id="run-append"),
        json=valid_body(target_step_id="step-1"),
    )

    assert response.status_code == 200
    assert response.json() == outcome


# -- real runtime / controller contract ------------------------------------


@pytest.fixture
def store(tmp_path):
    value = SQLiteStateStore(tmp_path / "state.db")
    yield value
    value.close()


def events_of(
    store: SQLiteStateStore, run_id: str, event_type: str
) -> list[dict]:
    return [
        event
        for event in store.load_events(run_id)
        if event["type"] == event_type
    ]


async def wait_for(predicate, *, attempts: int = 2000) -> None:
    for _ in range(attempts):
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition was not observed before the poll bound")


def tool_response(
    call_id: str, name: str = "write", **arguments
) -> LLMResponse:
    return LLMResponse(
        tool_calls=[{"id": call_id, "name": name, "arguments": arguments}]
    )


class ContractWorkspace:
    """Workspace boundary fake with deterministic commit/branch state."""

    def __init__(self) -> None:
        self.head = "base-commit"
        self.checkpoints: list[str] = []
        self.branches: list[tuple[str, str]] = []
        self.rolled_back_to: str | None = None

    def current_head(self) -> str:
        return self.head

    def create_checkpoint(self, step_id: str, metadata: dict | None = None):
        self.head = f"checkpoint-{step_id}"
        self.checkpoints.append(step_id)
        return SimpleNamespace(commit_hash=self.head, step_id=step_id)

    def has_checkpoint(self, step_id: str) -> bool:
        return step_id in self.checkpoints

    def create_branch(self, name: str, commit: str) -> str:
        self.branches.append((name, commit))
        return commit

    def rollback_to_step(self, step_id: str) -> None:
        self.rolled_back_to = step_id
        self.head = f"checkpoint-{step_id}"


class GatedLLM(ScriptedLLM):
    """Scripted LLM that blocks exactly once to leave a live in-flight call."""

    def __init__(
        self, responses: list[LLMResponse], *, gate_on_call: int
    ) -> None:
        super().__init__(responses)
        self.gate_on_call = gate_on_call
        self.calls = 0
        self.entered = asyncio.Event()
        self.gate = asyncio.Event()

    async def complete(
        self, messages, tools, *, run_id: str, step_id: str
    ) -> LLMResponse:
        self.calls += 1
        if self.calls == self.gate_on_call:
            self.entered.set()
            await self.gate.wait()
        return await super().complete(
            messages, tools, run_id=run_id, step_id=step_id
        )


class BlockingTools(FakeTools):
    """Tool boundary fake that blocks once on the Nth execution."""

    def __init__(self, *, block_at: int) -> None:
        super().__init__()
        self.block_at = block_at
        self.calls = 0
        self.blocked = asyncio.Event()
        self.gate = asyncio.Event()

    async def execute(self, name: str, args: dict, ctx):
        self.calls += 1
        if self.calls == self.block_at:
            self.blocked.set()
            await self.gate.wait()
        return await super().execute(name, args, ctx)


def make_runtime(store, llm, tools, workspace) -> HarnessRuntime:
    return HarnessRuntime(
        store=store,
        llm=llm,
        tools=tools,
        workspace=workspace,
        sandbox=None,
        tool_specs=SIDE_EFFECT_SPECS,
    )


@pytest.mark.asyncio
async def test_rewind_requires_target_step_id(
    store: SQLiteStateStore,
) -> None:
    """REWIND without a target defaults to the previous step.

    When no previous checkpoint exists, the same request is rejected instead of
    being guessed.  An explicitly empty target is a model/API validation error.
    """
    workspace = ContractWorkspace()
    tools = BlockingTools(block_at=3)
    llm = ScriptedLLM(
        [tool_response(f"step-{i}", i=i) for i in range(1, 6)]
        + [LLMResponse(content="done")]
    )
    runtime = make_runtime(store, llm, tools, workspace)
    controller = DuplexInterruptController(runtime)
    run_id = "run-rewind-default"

    task = asyncio.create_task(
        runtime.start({"goal": "rewind"}, run_id=run_id)
    )
    await wait_for(tools.blocked.is_set)

    outcome = await controller.interrupt(
        run_id,
        InterruptRequest(
            instruction="重来", mode=InterruptMode.REWIND_AND_BRANCH
        ),
    )
    result = await task

    assert result.status == RunState.COMPLETED
    assert outcome["status"] == "applied"
    assert workspace.rolled_back_to == "step-2"
    assert workspace.branches and workspace.branches[0][1] == "checkpoint-step-2"
    applied = events_of(store, run_id, "INTERRUPT_APPLIED")[0]["payload"]
    assert applied["target_step_id"] is None
    assert applied["rewound_to_step_id"] == "step-2"

    with pytest.raises(ValidationError):
        InterruptRequest(
            instruction="x",
            mode=InterruptMode.REWIND_AND_BRANCH,
            target_step_id="",
        )
    response = make_client(FakeRuntime()).post(
        ROUTE.format(run_id=run_id),
        json=valid_body(
            mode=InterruptMode.REWIND_AND_BRANCH.value,
            target_step_id="",
        ),
    )
    assert response.status_code == 422

    # No previous checkpoint: an absent target cannot silently mean "step 0".
    workspace_no_prev = ContractWorkspace()
    tools_no_prev = BlockingTools(block_at=1)
    runtime_no_prev = make_runtime(
        store,
        ScriptedLLM([tool_response("step-1"), LLMResponse(content="done")]),
        tools_no_prev,
        workspace_no_prev,
    )
    controller_no_prev = DuplexInterruptController(runtime_no_prev)
    run_id_no_prev = "run-rewind-no-previous"
    task_no_prev = asyncio.create_task(
        runtime_no_prev.start({"goal": "no previous"}, run_id=run_id_no_prev)
    )
    await wait_for(tools_no_prev.blocked.is_set)

    rejected_outcome = await controller_no_prev.interrupt(
        run_id_no_prev,
        InterruptRequest(
            instruction="重来", mode=InterruptMode.REWIND_AND_BRANCH
        ),
    )
    rejected_result = await task_no_prev

    assert rejected_result.status == RunState.WAITING_APPROVAL
    assert rejected_outcome["status"] == "rejected"
    assert rejected_outcome["reason"] == "checkpoint_not_found"
    assert workspace_no_prev.branches == []
    rejected = events_of(
        store, run_id_no_prev, "INTERRUPT_REJECTED"
    )[0]["payload"]
    assert rejected["reason"] == "checkpoint_not_found"
    assert rejected["target_step_id"] is None


@pytest.mark.asyncio
async def test_append_ignores_target_step_id(
    store: SQLiteStateStore,
) -> None:
    workspace = ContractWorkspace()
    llm = GatedLLM(
        [tool_response("step-1"), LLMResponse(content="done")],
        gate_on_call=2,
    )
    runtime = make_runtime(store, llm, FakeTools(), workspace)
    controller = DuplexInterruptController(runtime)
    run_id = "run-append-contract"

    task = asyncio.create_task(
        runtime.start({"goal": "append"}, run_id=run_id)
    )
    await wait_for(llm.entered.is_set)

    outcome = await controller.interrupt(
        run_id,
        InterruptRequest(
            instruction="add logging",
            mode=InterruptMode.APPEND_CONSTRAINT,
            target_step_id="step-1",
        ),
    )
    result = await task

    assert result.status == RunState.COMPLETED
    assert outcome["status"] == "applied"
    assert outcome["ignored_target_step_id"] is True
    applied = events_of(store, run_id, "INTERRUPT_APPLIED")[0]["payload"]
    assert applied["ignored_target_step_id"] is True
    assert workspace.branches == []
    assert workspace.rolled_back_to is None


# -- OpenAPI ↔ InterruptRequest schema contract ----------------------------


def _collect_refs(value: Any, refs: set[str]) -> None:
    if isinstance(value, dict):
        ref = value.get("$ref")
        if isinstance(ref, str):
            refs.add(ref)
        for item in value.values():
            _collect_refs(item, refs)
    elif isinstance(value, list):
        for item in value:
            _collect_refs(item, refs)


def _normalise(value: Any) -> Any:
    """Drop titles/None defaults and align ref prefixes for comparison.

    FastAPI's OpenAPI omits an explicit ``default: null`` for nullable fields
    even though Pydantic includes it; a nullable optional field with no default
    means null on both sides, so that key is normalised away.
    """
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if key == "title":
                continue
            if key == "default" and item is None:
                continue
            if key == "$ref" and isinstance(item, str):
                item = item.replace(
                    "#/components/schemas/", "#/$defs/"
                )
            result[key] = _normalise(item)
        return result
    if isinstance(value, list):
        return [_normalise(item) for item in value]
    return value


def openapi_request_schema(app) -> dict[str, Any]:
    root = app.openapi()
    body = root["paths"][ROUTE]["post"]["requestBody"]
    schema = deepcopy(body["content"]["application/json"]["schema"])
    ref = schema.get("$ref")
    if isinstance(ref, str):
        name = ref.rsplit("/", 1)[-1]
        schema = deepcopy(root["components"]["schemas"][name])
    refs: set[str] = set()
    _collect_refs(schema, refs)
    defs: dict[str, Any] = {}
    for ref in refs:
        name = ref.rsplit("/", 1)[-1]
        component = root["components"]["schemas"].get(name)
        if component is not None:
            defs[name] = deepcopy(component)
    if defs:
        schema["$defs"] = defs
    return schema


def test_api_matches_interrupt_request_schema() -> None:
    app = create_app(FakeRuntime())
    actual = _normalise(openapi_request_schema(app))
    expected = _normalise(InterruptRequest.model_json_schema())

    assert actual == expected
