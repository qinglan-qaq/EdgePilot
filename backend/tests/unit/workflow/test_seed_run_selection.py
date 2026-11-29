"""演示种子脚本：待审批视觉联动运行的选择与无人值守审批。

与 ``test_trigger_workflow_dsl.py`` 分开：那边锁定 DSL 结构、校验与发布幂等，
这里锁定 ``--run`` 的审批接缝——只自动审批“视觉联动产生且仍在等待审批”的
运行，避免把手工运行或已结束运行误送审批。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

BACKEND_ROOT = Path(__file__).resolve().parents[3]
SEED_SCRIPT = BACKEND_ROOT / "scripts" / "seed_workflow_demo.py"


def load_seed_module() -> Any:
    """按文件路径加载种子脚本，避免要求 scripts/ 成为包。"""
    spec = importlib.util.spec_from_file_location(
        "seed_workflow_demo_selection", SEED_SCRIPT
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _vision_run(run_id: int) -> dict:
    return {
        "id": run_id,
        "status": "waiting_approval",
        "trigger_type": "event",
        "trigger_payload": {
            "source": "vision",
            "vision_task_uid": f"uid-{run_id}",
        },
    }


def test_selects_waiting_vision_event_run() -> None:
    module = load_seed_module()
    hit = _vision_run(8)

    assert module.select_pending_vision_runs([hit]) == [hit]


def test_ignores_non_event_trigger() -> None:
    module = load_seed_module()
    manual = {
        **_vision_run(9),
        "trigger_type": "manual",
    }

    assert module.select_pending_vision_runs([manual]) == []


def test_ignores_non_waiting_run() -> None:
    module = load_seed_module()
    finished = {
        **_vision_run(10),
        "status": "succeeded",
    }

    assert module.select_pending_vision_runs([finished]) == []


def test_ignores_run_without_trigger_payload() -> None:
    module = load_seed_module()
    missing_payload = {
        **_vision_run(11),
        "trigger_payload": None,
    }

    assert module.select_pending_vision_runs([missing_payload]) == []


class FakeRunApi:
    """只实现列表与审批路由，记录实际发出的请求。"""

    def __init__(self, items: list[dict]) -> None:
        self.items = items
        self.list_params: dict | None = None
        self.approvals: list[tuple[int, dict]] = []

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        if method == "GET" and path == "/runs":
            self.list_params = kwargs.get("params")
            return {
                "items": list(self.items),
                "total": len(self.items),
                "page": 1,
                "size": 20,
            }
        if method == "POST" and path.startswith("/runs/") and path.endswith("/approve"):
            run_id = int(path.split("/")[2])
            self.approvals.append((run_id, kwargs.get("json") or {}))
            return {"id": run_id, "status": "running"}
        raise AssertionError(f"未预期的请求：{method} {path}")


async def test_approve_pending_vision_runs_only_approves_selected() -> None:
    module = load_seed_module()
    api = FakeRunApi(
        [
            _vision_run(8),
            {**_vision_run(9), "trigger_type": "manual"},
            {**_vision_run(10), "status": "succeeded"},
        ]
    )

    result = await module._approve_pending_vision_runs(api, api)

    assert result == {"approved": [8]}
    assert api.list_params == {"page": 1, "size": 20}
    assert api.approvals == [(8, {"comment": "演示自动审批：视觉联动运行"})]
