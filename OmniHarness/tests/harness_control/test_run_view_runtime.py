"""RunView projection through a real ``HarnessRuntime``.

The control-plane view test uses the real runtime with LLM/tool/workspace
boundary fakes so ``current_step_id``, ``budget`` and ``workspace_commit`` come
from the runtime's own projection instead of a fake seam.  A second test reads
an unloaded run from the persisted store and proves the projection appends no
events and writes no snapshot.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from harness_control.models import CreateRunRequest
from harness_control.service import HarnessControlService
from runtime.engine import HarnessRuntime
from runtime.governance import BudgetConfig, BudgetGuard
from runtime.models import (
    HarnessError,
    LLMResponse,
    RunResult,
    RunState,
    RuntimeConfig,
    ToolSpec,
)
from runtime.state_store import SQLiteStateStore
from tests.runtime.support import FakeTools, FakeWorkspace, ScriptedLLM


def make_real_runtime(
    store: SQLiteStateStore,
    *,
    workspace: FakeWorkspace | None = None,
) -> HarnessRuntime:
    workspace = workspace or FakeWorkspace()
    return HarnessRuntime(
        store=store,
        llm=ScriptedLLM(
            [
                LLMResponse(
                    tool_calls=[
                        {"id": "c1", "name": "write", "arguments": {"x": 1}}
                    ],
                    usage={"total_tokens": 5},
                ),
                LLMResponse(content="done", usage={"total_tokens": 5}),
            ]
        ),
        tools=FakeTools(
            specs=[ToolSpec(name="write", side_effect=True, idempotent=True)]
        ),
        workspace=workspace,
        sandbox=object(),
        budget=BudgetGuard(BudgetConfig()),
    )


@pytest.mark.asyncio
async def test_run_view_projects_real_runtime_after_tool_boundary(
    tmp_path,
) -> None:
    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        runtime = make_real_runtime(store)
        service = HarnessControlService(lambda workspace_id: runtime)

        view = await service.create(
            CreateRunRequest(task={"goal": "write"}, workspace_id="ws1")
        )
        run_id = view.run_id
        result = await service.wait(run_id)
        assert result.status == RunState.COMPLETED
        assert result.tool_calls == 1

        final = await service.get(run_id)
        assert final.status == RunState.COMPLETED
        assert final.current_step_id == f"{run_id}:plan-1"
        assert final.workspace_commit == "checkpoint-c1"
        assert final.budget["run_id"] == run_id
        assert final.budget["consumed"] == 10
        assert final.budget["reserved"] == 0

        # The same projection read directly from the real runtime.
        direct = await runtime.view(run_id)
        assert direct["current_step_id"] == final.current_step_id
        assert direct["budget"] == final.budget
        assert direct["workspace_commit"] == final.workspace_commit
    finally:
        store.close()


@pytest.mark.asyncio
async def test_view_replays_unloaded_run_without_writing(tmp_path) -> None:
    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        producer = make_real_runtime(store)
        result = await producer.start(
            {"goal": "write"}, RuntimeConfig(), run_id="replay-run"
        )
        assert result.status == RunState.COMPLETED

        events_before = store.load_events("replay-run")
        snapshot_before = store.load_latest_snapshot("replay-run")

        reader = HarnessRuntime(
            store=store,
            llm=ScriptedLLM([]),
            tools=FakeTools(),
            workspace=object(),
            sandbox=object(),
            budget=BudgetGuard(BudgetConfig()),
        )
        projection = await reader.view("replay-run")

        assert projection["current_step_id"] == "replay-run:plan-1"
        assert projection["workspace_commit"] == "checkpoint-c1"
        assert projection["budget"]["consumed"] == 10
        assert len(store.load_events("replay-run")) == len(events_before)
        assert store.load_latest_snapshot("replay-run") == snapshot_before
    finally:
        store.close()


class ViewErrorRuntime:
    """Minimal runtime seam whose view can be made to fail on demand."""

    def __init__(self) -> None:
        self.fail_with: Exception | None = None

    async def start(self, task, config=None, *, run_id=None, trace_id=None):
        return RunResult(
            run_id=run_id,
            trace_id=trace_id or "trace-1",
            status=RunState.COMPLETED,
            started_at=datetime.now(timezone.utc),
        )

    async def status(self, run_id):
        return RunState.COMPLETED

    async def view(self, run_id):
        if self.fail_with is not None:
            raise self.fail_with
        return {
            "current_step_id": None,
            "budget": {},
            "workspace_commit": None,
        }


@pytest.mark.asyncio
async def test_view_reraises_state_store_corruption() -> None:
    runtime = ViewErrorRuntime()
    service = HarnessControlService(lambda workspace_id: runtime)
    view = await service.create(
        CreateRunRequest(task={"goal": "x"}, workspace_id="ws1")
    )
    await service.wait(view.run_id)

    runtime.fail_with = HarnessError(
        "state_store_corrupt", "event stream is not contiguous"
    )
    with pytest.raises(HarnessError) as exc_info:
        await service.get(view.run_id)
    assert exc_info.value.code == "state_store_corrupt"
