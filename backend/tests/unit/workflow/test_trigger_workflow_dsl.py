"""视觉事件研判触发工作流的 DSL 结构与校验器测试。

覆盖 spec：docs/specs/2026-11-29-vision-triage-workflow-design.md

用例只读 ``scripts/seed_workflow_demo.py`` 里的 DSL 构造函数与描述常量，
不启动 HTTP 服务、不直接访问数据库；但 ``tests/conftest.py`` 的 session 级
autouse ``migrated_db`` 仍会连接测试库，所以导入本文件即需要 Postgres。
发布幂等性由后续任务的用例补充。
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
    """描述会经 ``_ensure_workflow`` 的 PATCH 写进 UI，必须反映真实链路。"""
    description = load_seed_module().VISION_TRIGGER_WORKFLOW_DESCRIPTION

    assert "分析" in description
    assert "审批" in description
    assert "报告" in description
    assert "直达结束" not in description
