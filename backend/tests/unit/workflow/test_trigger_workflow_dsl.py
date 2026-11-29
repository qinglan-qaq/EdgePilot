"""视觉事件研判触发工作流的 DSL 与发布幂等测试。

覆盖 spec：docs/specs/2026-11-29-vision-triage-workflow-design.md
只测进程内公开接缝，不依赖数据库与 HTTP 服务。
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
