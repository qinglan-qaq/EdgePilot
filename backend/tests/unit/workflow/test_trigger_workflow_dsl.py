"""视觉事件研判触发工作流的 DSL 结构、校验器与发布幂等测试。

覆盖 spec：docs/specs/2026-11-29-vision-triage-workflow-design.md

用例读取 ``scripts/seed_workflow_demo.py`` 里的 DSL 构造函数与描述常量，
用真实校验器检查 DSL，并用 ``FakeApi`` 驱动 ``_ensure_workflow`` 验证发布
幂等：首次创建即发布，DSL 未变时不重复发布，DSL 变化时发布新版本。
测试不启动 HTTP 服务、不直接访问数据库；但 ``tests/conftest.py`` 的 session
级 autouse ``migrated_db`` 仍会连接测试库，所以导入本文件即需要 Postgres。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

from app.workflow.validator import validate_dsl

BACKEND_ROOT = Path(__file__).resolve().parents[3]
SEED_SCRIPT = BACKEND_ROOT / "scripts" / "seed_workflow_demo.py"


def load_seed_module() -> Any:
    """按文件路径加载种子脚本，避免要求 scripts/ 成为包。"""
    spec = importlib.util.spec_from_file_location("seed_workflow_demo", SEED_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_trigger_dsl_is_full_chain() -> None:
    dsl = load_seed_module()._trigger_workflow_dsl()
    nodes = {node["id"]: node for node in dsl["nodes"]}

    assert len(dsl["nodes"]) == 7
    assert sum(1 for node in dsl["nodes"] if node["type"] == "agent") == 2
    assert nodes["vision"]["agent"] == "demo-vision"
    assert nodes["report"]["agent"] == "demo-report"
    # spec §4.2：vision 透传整份 $input，report 显式映射 input/vision。
    assert "input_map" not in nodes["vision"]
    assert nodes["report"]["input_map"] == {
        "input": "$input",
        "vision": "$vision.output",
    }
    assert nodes["approval"]["approvers"] == ["operator"]
    assert nodes["approval"]["timeout_ms"] == 3_600_000
    assert nodes["condition"]["expression"] == "$vision.output.summary != ''"

    edges = {(edge["from"], edge["to"], edge.get("when")) for edge in dsl["edges"]}
    assert edges == {
        ("start", "vision", None),
        ("vision", "condition", None),
        ("condition", "approval", "true"),
        ("condition", "end_insufficient", "false"),
        ("approval", "report", None),
        ("report", "end_report", None),
    }


def test_trigger_dsl_passes_validator() -> None:
    dsl = load_seed_module()._trigger_workflow_dsl()

    report = validate_dsl(dsl, known_agents={"demo-vision", "demo-report"})

    assert report.node_count == 7
    assert report.valid, [issue.message for issue in report.errors]


def test_trigger_workflow_description_names_real_chain() -> None:
    """描述必须反映真实链路：创建时随 POST 写入，仅在 DSL 变化时才经 PATCH 更新。"""
    description = load_seed_module().VISION_TRIGGER_WORKFLOW_DESCRIPTION

    assert "分析" in description
    assert "条件" in description
    # 正向断言完整链路，而不是裸"审批"，避免"无需审批"这类否定表述被误判为通过。
    assert "分析 → 条件 → 审批 → 报告" in description
    assert "直达结束" not in description


class FakeApi:
    """只实现 _ensure_workflow 用到的路由，记录发布次数。"""

    def __init__(self) -> None:
        self.workflow: dict | None = None
        self.versions: list[dict] = []

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: dict | None = None,
        params: dict | None = None,
    ) -> Any:
        if method == "GET" and path == "/workflows":
            # 真实列表接口返回 WorkflowListItem，不含 dsl；这里同样投影掉，
            # 避免 _ensure_workflow 误用列表项里的 dsl 比对时静默通过。
            items = (
                [{"id": self.workflow["id"], "name": self.workflow["name"]}]
                if self.workflow
                else []
            )
            return {"items": items}
        if method == "POST" and path == "/workflows":
            assert json is not None
            self.workflow = {"id": 1, "name": json["name"], "dsl": json["dsl"]}
            return dict(self.workflow)
        if method == "GET" and path == "/workflows/1":
            assert self.workflow is not None
            return dict(self.workflow)
        if method == "PATCH" and path == "/workflows/1":
            assert json is not None and self.workflow is not None
            self.workflow = {**self.workflow, **json}
            return dict(self.workflow)
        if method == "GET" and path == "/workflows/1/versions":
            return list(self.versions)
        if method == "POST" and path == "/workflows/1/publish":
            assert self.workflow is not None
            self.versions.append(
                {"version": len(self.versions) + 1, "dsl": self.workflow["dsl"]}
            )
            return {"version": len(self.versions)}
        raise AssertionError(f"未预期的请求：{method} {path}")


async def test_publish_is_idempotent_for_same_dsl() -> None:
    module = load_seed_module()
    api = FakeApi()
    dsl = module._trigger_workflow_dsl()

    _, created = await module._ensure_workflow(
        api, "视觉事件研判（演示）", "说明", dsl
    )
    _, published_again = await module._ensure_workflow(
        api, "视觉事件研判（演示）", "说明", dsl
    )

    assert created is True
    assert published_again is False
    assert len(api.versions) == 1


async def test_changed_dsl_publishes_new_version() -> None:
    module = load_seed_module()
    api = FakeApi()
    dsl = module._trigger_workflow_dsl()

    await module._ensure_workflow(api, "视觉事件研判（演示）", "说明", dsl)
    changed = {**dsl, "edges": dsl["edges"][:-1]}
    _, published_again = await module._ensure_workflow(
        api, "视觉事件研判（演示）", "说明", changed
    )

    assert published_again is True
    assert len(api.versions) == 2
    # 版本数与工作流本体都要携带新 DSL；只数版本会漏掉"发布旧 DSL"。
    assert api.versions[-1]["dsl"] == changed
    assert api.workflow is not None and api.workflow["dsl"] == changed
