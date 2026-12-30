"""Idempotency lease ownership, expiry and stale-owner settlement protection."""

from __future__ import annotations

import asyncio

import pytest

from runtime.idempotency import IdempotentToolWrapper
from runtime.models import ToolResult
from runtime.state_store import SQLiteStateStore
from tests.runtime.support import FakeTools


class _TakeoverTools(FakeTools):
    """First call is gated in flight; a later call settles immediately."""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0

    async def execute(self, name: str, args: dict, ctx):
        self.calls += 1
        call = self.calls
        self.executions.append(f"{name}:{call}")
        if call == 1:
            self.started.set()
            await self.release.wait()
            return ToolResult(ok=True, data={"owner": "first"})
        return ToolResult(ok=True, data={"owner": "second"})


def test_expired_lease_can_be_taken_over_and_stale_owner_cannot_settle(
    tmp_path,
) -> None:
    store = SQLiteStateStore(tmp_path / "lease.db")
    try:
        assert store.claim_idempotent(
            "k", "r", "s", {"attempts": 1},
            owner_token="owner-a", lease_seconds=0,
        )
        lease = store.get_idempotent_lease("k")
        assert lease is not None
        assert lease["owner_token"] == "owner-a"
        assert lease["lease_expires_at"] is not None

        # Fresh lease cannot be stolen.
        assert store.claim_idempotent(
            "fresh", "r", "s", {"attempts": 1},
            owner_token="owner-a", lease_seconds=60,
        )
        assert not store.claim_idempotent(
            "fresh", "r", "s", {"attempts": 1},
            expected_status="running",
            owner_token="owner-b", lease_seconds=60,
        )
        assert store.get_idempotent_lease("fresh")["owner_token"] == "owner-a"

        # Expired lease is taken over atomically.
        assert store.claim_idempotent(
            "k", "r", "s", {"attempts": 1},
            expected_status="running",
            owner_token="owner-b", lease_seconds=60,
        )
        assert store.get_idempotent_lease("k")["owner_token"] == "owner-b"

        # The stale owner can no longer overwrite the new owner's row.
        assert not store.settle_idempotent(
            "k", "r", "s", "succeeded",
            {"ok": True, "data": {"owner": "first"}, "attempts": 1},
            owner_token="owner-a",
        )
        assert store.get_idempotent("k")["status"] == "running"
        assert store.settle_idempotent(
            "k", "r", "s", "succeeded",
            {"ok": True, "data": {"owner": "second"}, "attempts": 1},
            owner_token="owner-b",
        )
        cached = store.get_idempotent("k")
        assert cached["status"] == "succeeded"
        assert cached["result"]["data"] == {"owner": "second"}
    finally:
        store.close()


@pytest.mark.asyncio
async def test_stale_wrapper_owner_cannot_overwrite_takeover_result(
    tmp_path,
) -> None:
    path = tmp_path / "takeover.db"
    store_a = SQLiteStateStore(path)
    store_b = SQLiteStateStore(path)
    tools = _TakeoverTools()
    first = IdempotentToolWrapper(tools, store_a, lease_ttl=0)
    second = IdempotentToolWrapper(tools, store_b, lease_ttl=60)
    try:
        first_task = asyncio.create_task(
            first.execute(
                run_id="r", step_id="s", tool_name="notify",
                args={"x": 1}, idempotent=False,
            )
        )
        await tools.started.wait()

        taken = await second.execute(
            run_id="r", step_id="s", tool_name="notify",
            args={"x": 1}, idempotent=False,
        )
        assert taken.ok is True
        assert taken.data == {"owner": "second"}
        assert taken.idempotent_reused is False

        tools.release.set()
        first_result = await first_task
        assert first_result.data == {"owner": "first"}

        cached = store_a.get_idempotent(
            first._key("r", "s", "notify", {"x": 1})
        )
    finally:
        tools.release.set()
        store_a.close()
        store_b.close()

    assert tools.executions == ["notify:1", "notify:2"]
    assert cached is not None
    assert cached["status"] == "succeeded"
    assert cached["result"]["data"] == {"owner": "second"}
