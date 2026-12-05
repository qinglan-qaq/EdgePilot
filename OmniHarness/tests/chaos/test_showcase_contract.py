"""Contract tests for the four-scenario P5 showcase (spec §10.5, Task 9).

These tests never touch Docker or the network.  They pin the public shape of
``e2e_showcase.py`` so the real acceptance run cannot silently lose a scenario,
a budget, an artifact directory or a required endpoint.
"""

from __future__ import annotations

import ast
import importlib.util
import sys
from pathlib import Path

CHAOS_DIR = Path(__file__).resolve().parent
E2E_PATH = CHAOS_DIR / "e2e_showcase.py"

SCENARIO_NAMES = (
    "sync",
    "offline_conflict",
    "swarm_gate",
    "interrupt_replay",
)

SCENARIO_FUNCTIONS = tuple(f"scenario_{name}" for name in SCENARIO_NAMES)

REQUIRED_ENDPOINTS = (
    "127.0.0.1:8100",
    "127.0.0.1:8101",
    "127.0.0.1:8102",
    "127.0.0.1:8474",
    "/api/v1/runs",
    "/internal/v1/workspaces",
    "/internal/v1/sandboxes",
    "files/batch",
    "swarm/agents",
    "swarm/merge",
    "/internal/notify_cloud_change",
    "/internal/conflicts/",
)

REQUIRED_TOKENS = (
    "HARNESS_CONTROL_TOKEN",
    "dev-control-token",
    "HARNESS_ENGINE_TOKEN",
    "HARNESS_SYNC_TOKEN",
    "dev-sync-token",
    "HARNESS_SYNC_BUDGET_MS",
)


def _load_module():
    assert E2E_PATH.is_file(), f"missing showcase runner: {E2E_PATH}"
    spec = importlib.util.spec_from_file_location("showcase_e2e", E2E_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_e2e_declares_exactly_the_four_scenarios() -> None:
    module = _load_module()

    for function_name, scenario_name in zip(
        SCENARIO_FUNCTIONS, SCENARIO_NAMES
    ):
        assert callable(getattr(module, function_name, None)), (
            f"{function_name} is not callable"
        )
        assert scenario_name in module.SCENARIO_ORDER

    assert list(module.SCENARIO_ORDER) == list(SCENARIO_NAMES)

    tree = ast.parse(E2E_PATH.read_text(encoding="utf-8"))
    defined = [
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name.startswith("scenario_")
    ]
    assert sorted(defined) == sorted(SCENARIO_FUNCTIONS)


def test_total_budget_is_180_seconds() -> None:
    module = _load_module()

    assert module.TOTAL_BUDGET_SEC == 180
    assert module.SCENARIO_BUDGET_SEC <= module.TOTAL_BUDGET_SEC


def test_artifacts_directory_is_timestamped_under_tests_chaos() -> None:
    module = _load_module()

    assert Path(module.ARTIFACTS_DIR) == CHAOS_DIR / "artifacts"
    source = E2E_PATH.read_text(encoding="utf-8")
    assert "strftime" in source
    assert "mkdir" in source


def test_required_tokens_and_endpoints_are_wired() -> None:
    source = E2E_PATH.read_text(encoding="utf-8")

    for endpoint in REQUIRED_ENDPOINTS:
        assert endpoint in source, f"missing endpoint {endpoint!r}"
    for token in REQUIRED_TOKENS:
        assert token in source, f"missing token/env {token!r}"


def test_rich_is_optional_with_a_plain_text_fallback() -> None:
    source = E2E_PATH.read_text(encoding="utf-8")

    assert "from rich" in source
    assert "except ImportError" in source
    assert "Panel" in source
    assert "Table" in source
    assert "SCENARIO" in source
    assert "RESULT" in source
    assert "DURATION" in source


def test_scenarios_assert_real_events_and_use_only_sanctioned_writers() -> None:
    source = E2E_PATH.read_text(encoding="utf-8")

    # Scenario 1: sync latency + nested SYNC_EVENT span.
    assert "SYNC_EVENT" in source
    assert "files?path=" in source
    # Scenario 2: toxiproxy toggle, conflict artefact and record.
    assert "/proxies/sync" in source
    assert "local.conflict" in source
    # Scenario 3: real verification + conflict gate.
    assert "python -m pytest -q tests/fixture" in source
    assert "verification_failed" in source
    # Scenario 4: rewind/branch, process-group check, replay.
    assert "call-mock-step-2" in source
    assert "rewind/" in source
    assert "DETERMINISTIC_MOCK" in source
    # No host-side named-volume writes: all writes go through the daemon or
    # the engine's files/batch endpoint.
    assert "edge-daemon" in source
    assert "files/batch" in source


def test_main_exits_zero_only_for_four_passes() -> None:
    source = E2E_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)

    main = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "main"
    )
    main_source = ast.get_source_segment(source, main) or ""
    assert "sys.exit" in main_source
    assert "passed" in main_source
    assert "4" in main_source
    assert "180" in main_source or "TOTAL_BUDGET_SEC" in main_source
