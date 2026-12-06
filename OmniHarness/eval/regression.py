"""Baseline/candidate regression comparison (spec §9.4)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from .replayer import ReplayMode, ReplayResult

_METRIC_KEYS = (
    "completion_rate",
    "tool_error_rate",
    "avg_duration_ms",
    "avg_recovery_ms",
    "total_tokens",
    "total_cost",
)


class RegressionReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    baseline: str
    candidate: str
    total_cases: int
    metrics: dict[str, float | None]
    cases: list[dict]
    markdown: str


def _safe_delta(candidate: float | None, baseline: float | None) -> float | None:
    if candidate is None or baseline is None:
        return None
    return candidate - baseline


def _arm_metrics(results: list[ReplayResult]) -> dict[str, float | None]:
    total = len(results)
    completed = sum(
        1 for result in results if result.final_state == "COMPLETED"
    )
    tool_calls = sum(result.tool_calls for result in results)
    tool_errors = sum(result.tool_errors for result in results)
    costs = [result.total_cost for result in results]
    if not results or any(cost is None for cost in costs):
        total_cost: float | None = None
    else:
        total_cost = float(sum(cost for cost in costs if cost is not None))
    return {
        "completion_rate": completed / total if total else None,
        "tool_error_rate": tool_errors / tool_calls if tool_calls else None,
        "avg_duration_ms": (
            sum(result.duration_ms for result in results) / total
            if total
            else None
        ),
        "avg_recovery_ms": (
            sum(result.recovery_ms for result in results) / total
            if total
            else None
        ),
        "total_tokens": float(sum(result.total_tokens for result in results)),
        "total_cost": total_cost,
    }


def _fmt(value: float | None) -> str:
    if value is None:
        return "null"
    return f"{value:.4f}"


def _fmt_int(value: float | None) -> str:
    if value is None:
        return "null"
    return str(int(value)) if float(value).is_integer() else _fmt(value)


def _escape_cell(value: Any) -> str:
    """Make arbitrary text safe inside a Markdown table cell."""
    text = str(value)
    text = text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    return text.replace("|", "\\|")


_STATUS_SEVERITY = {"ok": 0, "mismatch": 1, "error": 2}


def _case_mark(baseline: ReplayResult, candidate: ReplayResult) -> str:
    if baseline.final_state != candidate.final_state:
        if candidate.final_state == "COMPLETED":
            return "+"
        if baseline.final_state == "COMPLETED":
            return "-"
    baseline_severity = _STATUS_SEVERITY.get(baseline.status, 2)
    candidate_severity = _STATUS_SEVERITY.get(candidate.status, 2)
    if baseline_severity != candidate_severity:
        return "+" if candidate_severity < baseline_severity else "-"
    for base_value, cand_value in (
        (baseline.tool_errors, candidate.tool_errors),
        (baseline.total_tokens, candidate.total_tokens),
        (baseline.duration_ms, candidate.duration_ms),
        (baseline.recovery_ms, candidate.recovery_ms),
        (baseline.total_cost, candidate.total_cost),
    ):
        if base_value is None or cand_value is None:
            continue
        if cand_value != base_value:
            return "+" if cand_value < base_value else "-"
    return "="


def _summary_mark(metrics: dict[str, float | None]) -> str:
    for key, lower_is_better in (
        ("completion_rate", False),
        ("tool_error_rate", True),
        ("total_tokens", True),
        ("avg_duration_ms", True),
        ("avg_recovery_ms", True),
        ("total_cost", True),
    ):
        delta = metrics.get(f"delta_{key}")
        if delta is None or delta == 0:
            continue
        better = delta < 0 if lower_is_better else delta > 0
        return "+" if better else "-"
    return "="


def _case_diff(
    baseline: ReplayResult, candidate: ReplayResult
) -> dict[str, Any]:
    return {
        "status_change": f"{baseline.status}->{candidate.status}",
        "completion_change": (
            f"{baseline.final_state}->{candidate.final_state}"
        ),
        "completed": int(candidate.final_state == "COMPLETED")
        - int(baseline.final_state == "COMPLETED"),
        "tool_calls": candidate.tool_calls - baseline.tool_calls,
        "tool_errors": candidate.tool_errors - baseline.tool_errors,
        "total_tokens": candidate.total_tokens - baseline.total_tokens,
        "duration_ms": candidate.duration_ms - baseline.duration_ms,
        "recovery_ms": candidate.recovery_ms - baseline.recovery_ms,
        "total_cost": _safe_delta(
            candidate.total_cost, baseline.total_cost
        ),
    }


def _arm_cell(result: ReplayResult) -> str:
    return (
        f"{result.final_state} {result.status} "
        f"tokens={result.total_tokens} "
        f"cost={_fmt(result.total_cost)}"
    )


def _summary_cell(metrics: dict[str, float | None]) -> str:
    return (
        f"completion_rate={_fmt(metrics['completion_rate'])} "
        f"tool_error_rate={_fmt(metrics['tool_error_rate'])} "
        f"avg_duration_ms={_fmt(metrics['avg_duration_ms'])} "
        f"avg_recovery_ms={_fmt(metrics['avg_recovery_ms'])} "
        f"total_tokens={_fmt_int(metrics['total_tokens'])} "
        f"total_cost={_fmt(metrics['total_cost'])}"
    )


def _markdown(
    cases: list[dict],
    baseline_metrics: dict[str, float | None],
    candidate_metrics: dict[str, float | None],
    metrics: dict[str, float | None],
) -> str:
    lines = [
        "| trace_id | baseline | candidate | diff |",
        "| --- | --- | --- | --- |",
    ]
    for case in cases:
        lines.append(
            f"| {_escape_cell(case['trace_id'])} | "
            f"{_arm_cell(case['_baseline_result'])} | "
            f"{_arm_cell(case['_candidate_result'])} | "
            f"{case['_mark']} |"
        )
    lines.append(
        f"| **summary** | {_summary_cell(baseline_metrics)} | "
        f"{_summary_cell(candidate_metrics)} | {_summary_mark(metrics)} |"
    )
    return "\n".join(lines)


class RegressionRunner:
    def __init__(self, replayer: Any) -> None:
        self.replayer = replayer

    async def _replay_arm(
        self,
        trace_id: str,
        mode: ReplayMode,
        label: str,
    ) -> ReplayResult:
        try:
            return await self.replayer.replay(
                trace_id,
                mode,
                llm_mode="live",
                llm_label=label,
            )
        except Exception as exc:
            return ReplayResult(
                trace_id=trace_id,
                mode=mode,
                status="error",
                final_state="FAILED",
                mismatches=[
                    {
                        "field": "replay_error",
                        "error": str(exc),
                        "error_type": type(exc).__name__,
                    }
                ],
            )

    async def run(
        self,
        dataset: list[str],
        *,
        baseline: str,
        candidate: str,
        mode: ReplayMode = ReplayMode.DETERMINISTIC_MOCK,
        output_md: Path,
    ) -> RegressionReport:
        baseline_results: list[ReplayResult] = []
        candidate_results: list[ReplayResult] = []
        cases: list[dict] = []

        for trace_id in dataset:
            base = await self._replay_arm(trace_id, mode, baseline)
            cand = await self._replay_arm(trace_id, mode, candidate)
            baseline_results.append(base)
            candidate_results.append(cand)
            case = {
                "trace_id": trace_id,
                "baseline": base.model_dump(mode="json"),
                "candidate": cand.model_dump(mode="json"),
                "diff": _case_diff(base, cand),
                # Internal-only keys used to render the same data as Markdown.
                "_baseline_result": base,
                "_candidate_result": cand,
                "_mark": _case_mark(base, cand),
            }
            cases.append(case)

        baseline_metrics = _arm_metrics(baseline_results)
        candidate_metrics = _arm_metrics(candidate_results)
        metrics: dict[str, float | None] = dict(candidate_metrics)
        for key in _METRIC_KEYS:
            metrics[f"baseline_{key}"] = baseline_metrics[key]
            metrics[f"delta_{key}"] = _safe_delta(
                candidate_metrics[key], baseline_metrics[key]
            )

        markdown = _markdown(
            cases, baseline_metrics, candidate_metrics, metrics
        )
        for case in cases:
            for internal in (
                "_baseline_result",
                "_candidate_result",
                "_mark",
            ):
                case.pop(internal, None)

        output_path = Path(output_md)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(markdown, encoding="utf-8", newline="\n")

        return RegressionReport(
            baseline=baseline,
            candidate=candidate,
            total_cases=len(dataset),
            metrics=metrics,
            cases=cases,
            markdown=markdown,
        )
