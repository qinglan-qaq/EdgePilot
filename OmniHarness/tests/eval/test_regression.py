"""Regression comparison metrics and Markdown report (P4 Task 5)."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from eval.regression import RegressionReport, RegressionRunner
from eval.replayer import ReplayMode, ReplayResult


def _result(
    trace_id: str,
    *,
    status: str = "ok",
    final_state: str = "COMPLETED",
    tool_calls: int = 0,
    tool_errors: int = 0,
    total_tokens: int = 0,
    total_cost: float | None = 0.0,
    duration_ms: int = 0,
    recovery_ms: int = 0,
) -> ReplayResult:
    return ReplayResult(
        trace_id=trace_id,
        mode=ReplayMode.DETERMINISTIC_MOCK,
        status=status,
        final_state=final_state,
        tool_calls=tool_calls,
        tool_errors=tool_errors,
        total_tokens=total_tokens,
        total_cost=total_cost,
        duration_ms=duration_ms,
        recovery_ms=recovery_ms,
    )


class FakeReplayer:
    """Boundary replayer whose results vary by trace and llm_label."""

    def __init__(
        self,
        results: dict[tuple[str, str], ReplayResult],
        errors: dict[tuple[str, str], BaseException] | None = None,
    ) -> None:
        self.results = results
        self.errors = errors or {}
        self.calls: list[tuple[str, str, str | None]] = []

    async def replay(
        self,
        trace_id: str,
        mode,
        *,
        llm_mode: str = "live",
        llm_label: str | None = None,
    ) -> ReplayResult:
        self.calls.append((trace_id, llm_mode, llm_label))
        assert llm_mode == "live", "RegressionRunner must request live LLMs"
        key = (trace_id, str(llm_label))
        if key in self.errors:
            raise self.errors[key]
        result = self.results[key]
        assert result.trace_id == trace_id
        return result


def _dataset_replayer() -> FakeReplayer:
    baseline = "v1"
    candidate = "v2"
    return FakeReplayer(
        {
            ("t1", baseline): _result(
                "t1",
                tool_calls=2,
                tool_errors=0,
                total_tokens=10,
                total_cost=0.10,
                duration_ms=100,
                recovery_ms=10,
            ),
            ("t2", baseline): _result(
                "t2",
                tool_calls=2,
                tool_errors=1,
                total_tokens=20,
                total_cost=0.20,
                duration_ms=200,
                recovery_ms=20,
            ),
            ("t3", baseline): _result(
                "t3",
                tool_calls=0,
                tool_errors=0,
                total_tokens=0,
                total_cost=None,
                duration_ms=50,
                recovery_ms=5,
            ),
            ("t1", candidate): _result(
                "t1",
                tool_calls=2,
                tool_errors=0,
                total_tokens=8,
                total_cost=0.05,
                duration_ms=80,
                recovery_ms=8,
            ),
            ("t2", candidate): _result(
                "t2",
                status="error",
                final_state="FAILED",
                tool_calls=1,
                tool_errors=1,
                total_tokens=15,
                total_cost=0.15,
                duration_ms=150,
                recovery_ms=15,
            ),
            ("t3", candidate): _result(
                "t3",
                tool_calls=0,
                tool_errors=0,
                total_tokens=0,
                total_cost=None,
                duration_ms=50,
                recovery_ms=5,
            ),
        }
    )


async def test_regression_report_metrics_and_markdown(
    tmp_path: Path,
) -> None:
    runner = RegressionRunner(_dataset_replayer())
    replayer = runner.replayer
    output_md = tmp_path / "reports" / "report.md"
    report = await runner.run(
        ["t1", "t2", "t3"],
        baseline="v1",
        candidate="v2",
        output_md=output_md,
    )

    assert isinstance(report, RegressionReport)
    assert report.baseline == "v1"
    assert report.candidate == "v2"
    assert report.total_cases == 3
    assert len(report.cases) == 3

    metrics = report.metrics
    assert metrics["completion_rate"] == pytest.approx(2 / 3)
    assert metrics["tool_error_rate"] == pytest.approx(1 / 3)
    assert metrics["avg_duration_ms"] == pytest.approx(280 / 3)
    assert metrics["avg_recovery_ms"] == pytest.approx(28 / 3)
    assert metrics["total_tokens"] == pytest.approx(23)
    assert metrics["total_cost"] is None

    assert metrics["baseline_completion_rate"] == pytest.approx(1.0)
    assert metrics["baseline_tool_error_rate"] == pytest.approx(0.25)
    assert metrics["baseline_avg_duration_ms"] == pytest.approx(350 / 3)
    assert metrics["baseline_avg_recovery_ms"] == pytest.approx(35 / 3)
    assert metrics["baseline_total_tokens"] == pytest.approx(30)
    assert metrics["baseline_total_cost"] is None

    assert metrics["delta_completion_rate"] == pytest.approx(-1 / 3)
    assert metrics["delta_tool_error_rate"] == pytest.approx(1 / 12)
    assert metrics["delta_avg_duration_ms"] == pytest.approx(-70 / 3)
    assert metrics["delta_avg_recovery_ms"] == pytest.approx(-7 / 3)
    assert metrics["delta_total_tokens"] == pytest.approx(-7)
    assert metrics["delta_total_cost"] is None

    by_trace = {case["trace_id"]: case for case in report.cases}
    assert by_trace["t1"]["diff"]["total_tokens"] == -2
    assert by_trace["t2"]["diff"]["completed"] == -1
    assert by_trace["t3"]["diff"]["total_cost"] is None

    lines = report.markdown.splitlines()
    assert "| trace_id | baseline | candidate | diff |" in lines
    rows = {
        line.split("|")[1].strip(): line
        for line in lines
        if line.startswith("| t")
        and line.split("|")[1].strip() != "trace_id"
    }
    assert set(rows) == {"t1", "t2", "t3"}
    assert rows["t1"].strip().endswith("| + |")
    assert rows["t2"].strip().endswith("| - |")
    assert rows["t3"].strip().endswith("| = |")
    assert any(line.startswith("| **summary**") for line in lines)

    assert output_md.read_bytes() == report.markdown.encode("utf-8")
    assert {label for _, _, label in replayer.calls} == {"v1", "v2"}
    assert {mode for _, mode, _ in replayer.calls} == {"live"}


async def test_regression_cost_is_null_when_either_arm_missing(
    tmp_path: Path,
) -> None:
    replayer = FakeReplayer(
        {
            ("t1", "v1"): _result("t1", total_cost=0.10),
            ("t1", "v2"): _result("t1", total_cost=None),
        }
    )
    report = await RegressionRunner(replayer).run(
        ["t1"],
        baseline="v1",
        candidate="v2",
        output_md=tmp_path / "report.md",
    )

    assert report.metrics["total_cost"] is None
    assert report.metrics["baseline_total_cost"] == pytest.approx(0.10)
    assert report.metrics["delta_total_cost"] is None
    assert report.cases[0]["diff"]["total_cost"] is None
    assert "total_cost=null" in report.markdown


async def test_regression_exception_becomes_error_case(
    tmp_path: Path,
) -> None:
    replayer = FakeReplayer(
        {
            ("t1", "v1"): _result("t1"),
            ("t2", "v1"): _result("t2"),
            ("t2", "v2"): _result("t2"),
        },
        errors={("t1", "v2"): RuntimeError("candidate arm exploded")},
    )
    report = await RegressionRunner(replayer).run(
        ["t1", "t2"],
        baseline="v1",
        candidate="v2",
        output_md=tmp_path / "report.md",
    )

    assert report.total_cases == 2
    first = next(case for case in report.cases if case["trace_id"] == "t1")
    assert first["candidate"]["status"] == "error"
    assert first["candidate"]["final_state"] == "FAILED"
    assert "candidate arm exploded" in str(
        first["candidate"]["mismatches"]
    )
    assert report.metrics["completion_rate"] == pytest.approx(0.5)


async def test_regression_baseline_exception_keeps_candidate(
    tmp_path: Path,
) -> None:
    replayer = FakeReplayer(
        {("t1", "v2"): _result("t1", total_tokens=5)},
        errors={("t1", "v1"): RuntimeError("baseline arm exploded")},
    )
    report = await RegressionRunner(replayer).run(
        ["t1"],
        baseline="v1",
        candidate="v2",
        output_md=tmp_path / "report.md",
    )

    assert ("t1", "live", "v2") in replayer.calls
    case = report.cases[0]
    assert case["baseline"]["status"] == "error"
    assert case["baseline"]["final_state"] == "FAILED"
    assert "baseline arm exploded" in str(case["baseline"]["mismatches"])
    assert case["candidate"]["status"] == "ok"
    assert case["candidate"]["total_tokens"] == 5
    assert case["diff"]["status_change"] == "error->ok"


async def test_regression_markdown_escapes_trace_id(tmp_path: Path) -> None:
    trace_id = "bad|id\nsecond"
    replayer = FakeReplayer(
        {
            (trace_id, "v1"): _result(trace_id),
            (trace_id, "v2"): _result(trace_id),
        }
    )
    report = await RegressionRunner(replayer).run(
        [trace_id],
        baseline="v1",
        candidate="v2",
        output_md=tmp_path / "report.md",
    )

    lines = report.markdown.splitlines()
    # header, separator, one data row, summary row
    assert len(lines) == 4
    assert lines[0] == "| trace_id | baseline | candidate | diff |"
    assert "bad\\|id second" in lines[2]
    assert report.cases[0]["trace_id"] == trace_id


async def test_regression_summary_mark_flags_worse_recovery(
    tmp_path: Path,
) -> None:
    replayer = FakeReplayer(
        {
            ("t1", "v1"): _result("t1", recovery_ms=10),
            ("t1", "v2"): _result("t1", recovery_ms=25),
        }
    )
    report = await RegressionRunner(replayer).run(
        ["t1"],
        baseline="v1",
        candidate="v2",
        output_md=tmp_path / "report.md",
    )

    assert report.metrics["delta_avg_recovery_ms"] == pytest.approx(15)
    summary = next(
        line
        for line in report.markdown.splitlines()
        if line.startswith("| **summary**")
    )
    assert summary.strip().endswith("| - |")


async def test_regression_case_mark_mismatch_to_ok_is_improvement(
    tmp_path: Path,
) -> None:
    replayer = FakeReplayer(
        {
            ("t1", "v1"): _result("t1", status="mismatch"),
            ("t1", "v2"): _result("t1", status="ok"),
        }
    )
    report = await RegressionRunner(replayer).run(
        ["t1"],
        baseline="v1",
        candidate="v2",
        output_md=tmp_path / "report.md",
    )

    assert report.cases[0]["diff"]["status_change"] == "mismatch->ok"
    row = next(
        line
        for line in report.markdown.splitlines()
        if line.startswith("| t1 ")
    )
    assert row.strip().endswith("| + |")


def test_regression_report_forbids_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        RegressionReport(
            baseline="v1",
            candidate="v2",
            total_cases=0,
            metrics={},
            cases=[],
            markdown="",
            unexpected=True,
        )
