import io
import json
import logging

from workspace.logging_utils import bind_context, configure_logging, log_context, reset_context


def test_json_formatter_emits_required_fields() -> None:
    stream = io.StringIO()
    logger = configure_logging(level=logging.INFO, stream=stream)
    token = bind_context(trace_id="trace-1", workspace_id="ws1")
    try:
        with log_context(sandbox_id="sb1", step_id="step-1"):
            logger.info(
                "exec finished",
                extra={"event": "sandbox_exec", "duration_ms": 12, "error_code": None},
            )
    finally:
        reset_context(token)
    stream.seek(0)

    payload = json.loads(stream.readline())

    assert payload["level"] == "info"
    assert payload["service"] == "workspace-engine"
    assert payload["event"] == "sandbox_exec"
    assert payload["trace_id"] == "trace-1"
    assert payload["workspace_id"] == "ws1"
    assert payload["sandbox_id"] == "sb1"
    assert payload["step_id"] == "step-1"
    assert payload["duration_ms"] == 12
    assert payload["run_id"] is None
    assert payload["error_code"] is None
    assert "ts" in payload
