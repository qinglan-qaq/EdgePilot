"""Real four-scenario showcase for OmniHarness Phase 5 (spec §10.5, Task 9).

Run it from the ``OmniHarness`` directory after starting the showcase stack:

    docker compose -f tests/chaos/docker-compose.showcase.yml up -d --build --wait
    python tests/chaos/e2e_showcase.py

Every scenario talks to the real compose services over HTTP (and to the
edge-daemon through ``docker compose exec``).  Cloud writes only go through the
workspace-engine ``files/batch`` API or the edge-daemon; assertions are
read-only.  Artifacts (traces, conflict files, merge results, replay reports)
land under ``tests/chaos/artifacts/<timestamp>/``.

``rich`` is optional: without it the runner prints plain-text panels/tables.
The process exits 0 only when all four scenarios PASS within the 180s budget.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

try:  # rich is a nice-to-have; CI often runs without it.
    from rich.console import Console
    from rich.panel import Panel
    from rich.table import Table

    _CONSOLE = Console()
    RICH_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised by the plain-text path
    _CONSOLE = None
    RICH_AVAILABLE = False

# --------------------------------------------------------------------------
# Configuration (all localhost; override via environment for other setups).
# --------------------------------------------------------------------------

CHAOS_DIR = Path(__file__).resolve().parent
OMNIHARNESS_DIR = CHAOS_DIR.parent.parent
REPO_DIR = OMNIHARNESS_DIR.parent
COMPOSE_FILE = CHAOS_DIR / "docker-compose.showcase.yml"
ARTIFACTS_DIR = CHAOS_DIR / "artifacts"
TRACE_ROOT = ARTIFACTS_DIR / "traces"

CONTROL_URL = os.environ.get("HARNESS_CONTROL_URL", "http://127.0.0.1:8100")
ENGINE_URL = os.environ.get("HARNESS_ENGINE_URL", "http://127.0.0.1:8101")
MOCK_LLM_URL = os.environ.get("HARNESS_MOCK_LLM_URL", "http://127.0.0.1:8102")
TOXIPROXY_URL = os.environ.get("TOXIPROXY_URL", "http://127.0.0.1:8474")

CONTROL_TOKEN = os.environ.get("HARNESS_CONTROL_TOKEN", "dev-control-token")
ENGINE_TOKEN = os.environ.get("HARNESS_ENGINE_TOKEN", "dev-token")
SYNC_TOKEN = os.environ.get("HARNESS_SYNC_TOKEN", "dev-sync-token")

WORKSPACE_ID = os.environ.get("HARNESS_WORKSPACE_ID", "demo-ws")
SYNC_BUDGET_MS = int(os.environ.get("HARNESS_SYNC_BUDGET_MS", "500"))

TOTAL_BUDGET_SEC = 180
# Per-scenario ceiling; the global budget still wins.
SCENARIO_BUDGET_SEC = 40

SCENARIO_ORDER = (
    "sync",
    "offline_conflict",
    "swarm_gate",
    "interrupt_replay",
)

LOCAL_ROOT = "/data/local"
META_LEDGER = f"/data/harness_meta/{WORKSPACE_ID}/checkpoints.jsonl"


class ScenarioError(RuntimeError):
    """A scenario assertion failed; the runner records FAIL, not PASS."""


class HttpError(ScenarioError):
    """Non-2xx HTTP response with the control/engine error envelope."""

    def __init__(self, status: int, url: str, detail: str) -> None:
        super().__init__(f"HTTP {status} from {url}: {detail[:500]}")
        self.status = status
        self.url = url
        self.detail = detail


class Budget:
    def __init__(self, seconds: int) -> None:
        self.deadline = time.monotonic() + seconds

    def remaining(self) -> float:
        return max(0.0, self.deadline - time.monotonic())

    def cap(self, timeout: float) -> float:
        value = min(float(timeout), self.remaining())
        if value <= 0.001:
            raise ScenarioError("total 180s budget exhausted")
        return value


_BUDGET: Budget | None = None


def _cap(timeout: float) -> float:
    return _BUDGET.cap(timeout) if _BUDGET is not None else float(timeout)


# --------------------------------------------------------------------------
# Output helpers
# --------------------------------------------------------------------------


def _print(message: str = "") -> None:
    if RICH_AVAILABLE:
        _CONSOLE.print(message)
    else:
        print(message)


def _panel(title: str, body: str, *, ok: bool = True) -> None:
    if RICH_AVAILABLE:
        _CONSOLE.print(
            Panel(
                body,
                title=title,
                border_style="green" if ok else "red",
                expand=False,
            )
        )
    else:
        print(f"===== {title} =====")
        print(body)
        print("=" * (12 + len(title)))


def _table(rows: list[tuple[str, str, str]], total_ms: int) -> None:
    if RICH_AVAILABLE:
        table = Table(
            title="OmniHarness P5 showcase · SCENARIO | RESULT | DURATION",
            header_style="bold",
        )
        table.add_column("SCENARIO")
        table.add_column("RESULT", justify="center")
        table.add_column("DURATION", justify="right")
        for name, result, duration in rows:
            style = "green" if result == "PASS" else "red"
            table.add_row(name, f"[{style}]{result}[/{style}]", duration)
        table.add_row("TOTAL", "", f"{total_ms / 1000:.2f}s")
        _CONSOLE.print(table)
    else:
        print("\nSCENARIO | RESULT | DURATION")
        print("-" * 46)
        for name, result, duration in rows:
            print(f"{name:<24} | {result:<6} | {duration:>8}")
        print(f"{'TOTAL':<24} | {'':<6} | {total_ms / 1000:>7.2f}s")


# --------------------------------------------------------------------------
# Artifacts
# --------------------------------------------------------------------------


def _write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _write_json(path: Path, value: Any) -> None:
    _write_bytes(
        path,
        (json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n").encode(
            "utf-8"
        ),
    )


def _write_text(path: Path, value: str) -> None:
    _write_bytes(path, value.encode("utf-8"))


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------


def _http(
    method: str,
    url: str,
    *,
    token: str | None = None,
    body: Any = None,
    raw: bool = False,
    timeout: float = 30.0,
) -> Any:
    headers: dict[str, str] = {}
    data: bytes | None = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=_cap(timeout)) as response:
            payload = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise HttpError(exc.code, url, detail) from exc
    except urllib.error.URLError as exc:
        raise ScenarioError(f"cannot reach {url}: {exc.reason}") from exc
    if raw:
        return payload
    if not payload:
        return {}
    try:
        return json.loads(payload)
    except json.JSONDecodeError as exc:
        raise ScenarioError(f"{url} returned non-JSON: {payload[:200]!r}") from exc


def _control(method: str, path: str, body: Any = None, *, raw: bool = False,
             timeout: float = 30.0) -> Any:
    return _http(
        method,
        CONTROL_URL + path,
        token=CONTROL_TOKEN,
        body=body,
        raw=raw,
        timeout=timeout,
    )


def _engine(method: str, path: str, body: Any = None, *, raw: bool = False,
            timeout: float = 30.0) -> Any:
    return _http(
        method,
        ENGINE_URL + path,
        token=ENGINE_TOKEN,
        body=body,
        raw=raw,
        timeout=timeout,
    )


def _sync(method: str, path: str, body: Any = None, *, timeout: float = 30.0) -> Any:
    return _http(
        method,
        CONTROL_URL + path,
        token=SYNC_TOKEN,
        body=body,
        timeout=timeout,
    )


def _toxiproxy(method: str, path: str, body: Any = None) -> Any:
    return _http(method, TOXIPROXY_URL + path, body=body, timeout=10.0)


# --------------------------------------------------------------------------
# Docker / compose helpers (no host-side named-volume writes).
# --------------------------------------------------------------------------


def _compose(*args: str, input: bytes | None = None,
             timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
    command = ["docker", "compose", "-f", str(COMPOSE_FILE), *args]
    return subprocess.run(
        command,
        cwd=str(OMNIHARNESS_DIR),
        input=input,
        capture_output=True,
        text=True,
        timeout=_cap(timeout),
    )


def _daemon_shell(script: str, *, input: bytes | None = None) -> str:
    # Binary stdin must not go through the text-mode helper: subprocess rejects
    # bytes input when text=True.
    result = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            str(COMPOSE_FILE),
            "exec",
            "-T",
            "edge-daemon",
            "sh",
            "-c",
            script,
        ],
        cwd=str(OMNIHARNESS_DIR),
        input=input,
        capture_output=True,
        timeout=_cap(60.0),
    )
    if result.returncode != 0:
        raise ScenarioError(
            f"edge-daemon exec failed ({result.returncode}): "
            f"{result.stderr.decode('utf-8', 'replace').strip()}"
        )
    return result.stdout.decode("utf-8", "replace")


def _local_write(relative: str, data: bytes) -> None:
    path = f"{LOCAL_ROOT}/{relative}"
    parent = path.rsplit("/", 1)[0]
    script = f"mkdir -p -- {shlex.quote(parent)} && cat > {shlex.quote(path)}"
    _daemon_shell(script, input=data)


def _local_read(relative: str) -> bytes:
    path = f"{LOCAL_ROOT}/{relative}"
    result = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            str(COMPOSE_FILE),
            "exec",
            "-T",
            "edge-daemon",
            "sh",
            "-c",
            f"cat -- {shlex.quote(path)}",
        ],
        cwd=str(OMNIHARNESS_DIR),
        capture_output=True,
        timeout=_cap(60),
    )
    if result.returncode != 0:
        raise ScenarioError(
            f"cannot read local {relative}: "
            f"{result.stderr.decode('utf-8', 'replace').strip()}"
        )
    return result.stdout


def _local_read_optional(relative: str) -> bytes | None:
    try:
        return _local_read(relative)
    except ScenarioError:
        return None


def _container_ids(label: str) -> list[str]:
    result = subprocess.run(
        ["docker", "ps", "-q", "--filter", f"label={label}"],
        capture_output=True,
        text=True,
        timeout=_cap(30),
    )
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def _docker_inspect(container_id: str, template: str) -> str:
    result = subprocess.run(
        ["docker", "inspect", "-f", template, container_id],
        capture_output=True,
        text=True,
        timeout=_cap(30),
    )
    return result.stdout.strip()


def _daemon_up() -> bool:
    result = _compose("ps", "-q", "edge-daemon")
    container_id = result.stdout.strip()
    if not container_id:
        return False
    return _docker_inspect(container_id.splitlines()[0], "{{.State.Running}}") == "true"


def _sleep_processes(container_id: str) -> list[str]:
    """Return real ``sleep 5`` command lines, excluding the pgrep wrapper."""
    script = 'pgrep -af "sleep 5" || true'
    result = subprocess.run(
        ["docker", "exec", container_id, "sh", "-c", script],
        capture_output=True,
        text=True,
        timeout=_cap(30),
    )
    return [
        line.strip()
        for line in result.stdout.splitlines()
        if line.strip() and "pgrep" not in line
    ]


def _pid_starttimes(container_id: str, pids: list[int]) -> dict[int, str]:
    """Return live (non-zombie) PID → kernel starttime for identity checks.

    Container PID namespaces recycle numbers fast, so a bare PID comparison
    would confuse the interrupted ``sleep`` with a new one started by the
    post-rewind replay.  ``/proc/<pid>/stat`` field 22 identifies the process
    instance; a zombie is already dead and is skipped.
    """
    if not pids:
        return {}
    joined = " ".join(str(pid) for pid in pids)
    script = (
        f"for pid in {joined}; do "
        '[ -r "/proc/$pid/stat" ] || continue; '
        'state=$(awk \'{print $3}\' "/proc/$pid/stat"); '
        'case "$state" in Z|X) continue ;; esac; '
        'start=$(awk \'{print $22}\' "/proc/$pid/stat"); '
        '[ -n "$start" ] && echo "$pid $start"; '
        "done; true"
    )
    result = subprocess.run(
        ["docker", "exec", container_id, "sh", "-c", script],
        capture_output=True,
        text=True,
        timeout=_cap(30),
    )
    identities: dict[int, str] = {}
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit():
            identities[int(parts[0])] = parts[1]
    return identities


def _branch_commit(branch: str) -> str:
    result = _compose(
        "exec",
        "-T",
        "workspace-engine",
        "git",
        f"--git-dir=/data/harness_meta/{WORKSPACE_ID}",
        "rev-parse",
        "--verify",
        f"refs/heads/{branch}",
    )
    if result.returncode != 0:
        raise ScenarioError(f"cannot resolve branch {branch!r}: {result.stderr.strip()}")
    return result.stdout.strip()


def _rewind_branches() -> list[str]:
    """Read the shadow repo (engine-private metadata, read-only)."""
    result = _compose(
        "exec",
        "-T",
        "workspace-engine",
        "git",
        f"--git-dir=/data/harness_meta/{WORKSPACE_ID}",
        f"--work-tree=/data/workspaces/{WORKSPACE_ID}",
        "branch",
        "--list",
        "rewind/*",
    )
    if result.returncode != 0:
        raise ScenarioError(f"cannot list rewind branches: {result.stderr.strip()}")
    return [
        line.replace("*", "", 1).strip()
        for line in result.stdout.splitlines()
        if line.strip()
    ]


# --------------------------------------------------------------------------
# Workspace / run / trace helpers
# --------------------------------------------------------------------------


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _engine_head() -> str:
    payload = _engine("GET", f"/internal/v1/workspaces/{WORKSPACE_ID}/head")
    commit = payload.get("commit_hash") if isinstance(payload, dict) else None
    if not commit:
        raise ScenarioError(f"engine returned no HEAD: {payload!r}")
    return str(commit)


def _cloud_read(path: str) -> bytes:
    quoted = urllib.parse.quote(path, safe="/")
    return _engine(
        "GET",
        f"/internal/v1/workspaces/{WORKSPACE_ID}/files?path={quoted}",
        raw=True,
    )


def _cloud_read_optional(path: str) -> bytes | None:
    try:
        return _cloud_read(path)
    except HttpError as exc:
        if exc.status == 404:
            return None
        raise


def _cloud_write(
    path: str,
    data: bytes,
    *,
    base_sha256: str | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    operation: dict[str, Any] = {
        "op": "UPSERT",
        "path": path,
        "sha256": _sha256(data),
        "patch_or_content": {
            "kind": "full",
            "data_b64": base64.b64encode(data).decode("ascii"),
        },
    }
    if base_sha256 is not None:
        operation["base_sha256"] = base_sha256
    result = _engine(
        "POST",
        f"/internal/v1/workspaces/{WORKSPACE_ID}/files/batch",
        {"batch_id": f"e2e-{uuid.uuid4().hex}", "ops": [operation]},
        timeout=timeout,
    )
    if result.get("applied") != 1 or result.get("conflicts") or result.get("failed"):
        raise ScenarioError(f"cloud write to {path} failed: {result!r}")
    return result


def _create_checkpoint(step_id: str) -> dict[str, Any]:
    return _control(
        "POST",
        f"/api/v1/workspaces/{WORKSPACE_ID}/checkpoints",
        {"step_id": step_id},
    )


def _checkpoint_commit(step_id: str) -> str:
    """Read the checkpoint ledger the engine writes (read-only)."""

    def lookup() -> str | None:
        result = _compose(
            "exec", "-T", "workspace-engine", "sh", "-c", f"cat -- {META_LEDGER}"
        )
        if result.returncode != 0:
            return None
        for line in result.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if record.get("step_id") == step_id and record.get("commit_hash"):
                return str(record["commit_hash"])
        return None

    commit = _wait_until(lookup, timeout=10.0, description=f"ledger {step_id}")
    return str(commit)


def _start_run(goal: str) -> dict[str, Any]:
    return _control(
        "POST",
        "/api/v1/runs",
        {
            "task": {"goal": goal},
            "workspace_id": WORKSPACE_ID,
            "tools": ["harness.exec", "harness.write_file", "harness.read_file"],
        },
    )


def _run_status(run_id: str) -> str:
    return str(_control("GET", f"/api/v1/runs/{run_id}")["status"])


def _cancel_run_quietly(run_id: str) -> None:
    try:
        _control("POST", f"/api/v1/runs/{run_id}/cancel")
    except Exception:  # noqa: BLE001 - cleanup is best effort
        pass


def _cancel_active_runs() -> None:
    """Leave demo-ws with no active run so the next scenario owns the lease."""
    try:
        runs = _control("GET", "/api/v1/runs")
    except Exception:  # noqa: BLE001 - preflight reports control failures
        return
    pending = [
        str(run["run_id"])
        for run in runs or []
        if str(run.get("status")) not in {"COMPLETED", "FAILED"}
    ]
    for run_id in pending:
        _cancel_run_quietly(run_id)
    # Cancellation releases the workspace lease asynchronously; wait for the
    # terminal status before the next scenario touches the workspace.
    deadline = time.monotonic() + 15.0
    for run_id in pending:
        while time.monotonic() < deadline:
            try:
                if _run_status(run_id) in {"COMPLETED", "FAILED"}:
                    break
            except Exception:  # noqa: BLE001 - already gone
                break
            time.sleep(0.1)


def _run_trace(run_id: str) -> dict[str, Any]:
    return _control("GET", f"/api/v1/runs/{run_id}/trace")


def _flatten(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    stack = list(nodes)
    while stack:
        node = stack.pop()
        result.append(node)
        stack.extend(node.get("children") or [])
    return result


def _disk_spans(trace_id: str) -> list[dict[str, Any]]:
    path = TRACE_ROOT / trace_id / "spans.jsonl"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    spans: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            spans.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return spans


def _wait_until(
    predicate: Callable[[], Any],
    *,
    timeout: float,
    interval: float = 0.05,
    description: str = "condition",
) -> Any:
    deadline = time.monotonic() + _cap(timeout)
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            value = predicate()
        except ScenarioError as exc:
            if isinstance(exc, HttpError) and exc.status >= 500:
                last_error = exc
            else:
                raise
        except Exception as exc:  # noqa: BLE001 - transient polling error
            last_error = exc
        else:
            if value:
                return value
        time.sleep(interval)
    raise ScenarioError(
        f"timed out waiting for {description}" + (
            f" (last error: {last_error!r})" if last_error else ""
        )
    )


def _wait_for_step_in_flight(run_id: str, step: int, *, timeout: float = 30.0) -> None:
    def check() -> bool:
        status = _run_status(run_id)
        if status in ("COMPLETED", "FAILED"):
            raise ScenarioError(f"run {run_id} reached {status} before step {step}")
        tree = _run_trace(run_id)["tree"]
        llm_spans = [
            span for span in _flatten(tree) if span.get("type") == "LLM_CALL"
        ]
        return status == "EXECUTING_TOOL" and len(llm_spans) >= step

    _wait_until(
        check,
        timeout=timeout,
        interval=0.05,
        description=f"run {run_id} to reach in-flight step {step}",
    )


def _save_trace(directory: Path, run_id: str, trace_id: str) -> None:
    try:
        _write_json(directory / f"trace-{run_id}.json", _run_trace(run_id))
    except ScenarioError as exc:
        _write_text(directory / f"trace-{run_id}.error.txt", str(exc))
    spans_path = TRACE_ROOT / trace_id / "spans.jsonl"
    if spans_path.is_file():
        _write_bytes(directory / f"spans-{trace_id}.jsonl", spans_path.read_bytes())


# --------------------------------------------------------------------------
# Scenario 1: edge -> cloud sync latency + SYNC_EVENT span
# --------------------------------------------------------------------------


def scenario_sync(run_dir: Path) -> str:
    directory = run_dir / "sync"
    directory.mkdir(parents=True, exist_ok=True)

    _create_checkpoint("e2e-base")
    initial_head = _engine_head()

    run = _start_run("sync showcase: write from edge, observe cloud latency")
    run_id = str(run["run_id"])
    trace_id = str(run["trace_id"])
    _wait_for_step_in_flight(run_id, 3)

    content = b"main.py synced from edge-daemon\n"
    started = time.monotonic()
    _local_write("app/main.py", content)
    write_done = time.monotonic()

    def cloud_has_content() -> bool:
        try:
            return _cloud_read("app/main.py") == content
        except HttpError as exc:
            if exc.status == 404:
                return False
            raise

    _wait_until(
        cloud_has_content,
        timeout=max(3.0, (SYNC_BUDGET_MS / 1000.0) * 3),
        interval=0.01,
        description="edge write to appear in the cloud workspace",
    )
    latency_ms = int((time.monotonic() - write_done) * 1000)
    _write_json(
        directory / "latency.json",
        {
            "measured_ms": latency_ms,
            "budget_ms": SYNC_BUDGET_MS,
            "started_monotonic": started,
            "write_done_monotonic": write_done,
        },
    )
    if latency_ms > SYNC_BUDGET_MS:
        raise ScenarioError(
            f"sync latency {latency_ms}ms exceeds HARNESS_SYNC_BUDGET_MS={SYNC_BUDGET_MS}"
        )

    def api_has_sync_span() -> bool:
        tree = _run_trace(run_id)["tree"]
        return any(span.get("type") == "SYNC_EVENT" for span in _flatten(tree))

    _wait_until(
        api_has_sync_span,
        timeout=5.0,
        description="control trace tree to expose SYNC_EVENT",
    )

    def disk_has_sync_span() -> dict[str, Any] | None:
        for span in _disk_spans(trace_id):
            if span.get("type") == "SYNC_EVENT" and (
                span.get("input") or {}
            ).get("path") == "app/main.py":
                return span
        return None

    sync_span = _wait_until(
        disk_has_sync_span,
        timeout=5.0,
        description="SYNC_EVENT span on disk with the synced path",
    )
    _save_trace(directory, run_id, trace_id)

    # Close the run; the SYNC_EVENT assertion above needed it open.
    _control("POST", f"/api/v1/runs/{run_id}/cancel")
    _write_json(
        directory / "run.json",
        {
            "run_id": run_id,
            "trace_id": trace_id,
            "initial_head": initial_head,
            "sync_span": sync_span,
        },
    )
    return (
        f"latency={latency_ms}ms (budget {SYNC_BUDGET_MS}ms); "
        f"SYNC_EVENT path=app/main.py; run={run_id}"
    )


# --------------------------------------------------------------------------
# Scenario 2: offline edge edit vs cloud edit resolves to .local.conflict
# --------------------------------------------------------------------------


def scenario_offline_conflict(run_dir: Path) -> str:
    directory = run_dir / "offline_conflict"
    directory.mkdir(parents=True, exist_ok=True)

    cloud_before = _cloud_read_optional("app/main.py")
    if cloud_before is None:
        # Scenario 2 must not depend on scenario 1 having synced anything.
        cloud_before = b"BASE\n"
        _cloud_write("app/main.py", cloud_before, timeout=10.0)
    base_sha = _sha256(cloud_before)
    local_content = b"LOCAL\n"
    cloud_content = b"CLOUD\n"

    proxy = _toxiproxy("POST", "/proxies/sync", {"enabled": False})
    if proxy.get("enabled") is not False:
        raise ScenarioError(f"toxiproxy did not disable the sync proxy: {proxy!r}")
    try:
        _local_write("app/main.py", local_content)
        _cloud_write("app/main.py", cloud_content, base_sha256=base_sha)
        time.sleep(1.1)  # hold the partition long enough to be unambiguous
    finally:
        proxy = _toxiproxy("POST", "/proxies/sync", {"enabled": True})
        if proxy.get("enabled") is not True:
            raise ScenarioError(f"toxiproxy did not re-enable the sync proxy: {proxy!r}")

    def notify() -> int:
        payload = _sync(
            "POST",
            "/internal/notify_cloud_change",
            {"workspace_id": WORKSPACE_ID, "changed_paths": ["app/main.py"]},
        )
        return int(payload.get("notified", 0))

    notified = _wait_until(
        lambda: (count := notify()) >= 1 and count,
        timeout=20.0,
        interval=0.25,
        description="sync gateway to find the edge-daemon connection",
    )
    if not notified:
        raise ScenarioError("notify_cloud_change never reached the edge-daemon")

    def converged() -> bool:
        if _cloud_read("app/main.py") != cloud_content:
            return False
        if _local_read_optional("app/main.py") != cloud_content:
            return False
        return (
            _local_read_optional("app/main.py.local.conflict") == local_content
        )

    _wait_until(
        converged,
        timeout=30.0,
        interval=0.1,
        description="cloud/local/conflict convergence",
    )

    records = _sync("GET", f"/internal/conflicts/{WORKSPACE_ID}").get("conflicts") or []
    matching = [
        record
        for record in records
        if record.get("path") == "app/main.py" and not record.get("resolved")
    ]
    if not matching:
        raise ScenarioError(f"no unresolved conflict record for app/main.py: {records!r}")

    if not _daemon_up():
        raise ScenarioError("edge-daemon container stopped during the conflict")

    _write_bytes(directory / "cloud-app-main.py", _cloud_read("app/main.py"))
    _write_bytes(
        directory / "local-app-main.py",
        _local_read_optional("app/main.py") or b"",
    )
    _write_bytes(
        directory / "local-app-main.py.local.conflict",
        _local_read_optional("app/main.py.local.conflict") or b"",
    )
    _write_json(directory / "conflicts.json", {"conflicts": records, "notified": notified})
    return (
        f"conflict record {matching[0].get('event_id')}; cloud=CLOUD; "
        f"local=CLOUD; .local.conflict=LOCAL; edge-daemon up"
    )


# --------------------------------------------------------------------------
# Scenario 3: swarm merge gate (pass / verification failure / conflict)
# --------------------------------------------------------------------------


_MODULE_BASE = (
    'VALUE = "base"\n'
    "\n"
    "\n"
    "def stable():\n"
    '    return "stable"\n'
).encode("utf-8")
_MODULE_A = (
    'VALUE = "A"\n'
    "\n"
    "\n"
    "def stable():\n"
    '    return "stable"\n'
).encode("utf-8")
_MODULE_B = (
    'VALUE = "base"\n'
    "\n"
    "\n"
    "def stable():\n"
    '    return "broken"\n'
).encode("utf-8")
_MODULE_C = (
    'VALUE = "C"\n'
    "\n"
    "\n"
    "def stable():\n"
    '    return "stable"\n'
).encode("utf-8")
_FIXTURE_TEST = (
    "from module import stable\n"
    "\n"
    "\n"
    "def test_stable():\n"
    '    assert stable() == "stable"\n'
).encode("utf-8")

_VERIFY_CMD = "python -m pytest -q tests/fixture"


def _sandbox_write(sandbox_id: str, relative: str, data: bytes) -> None:
    encoded = base64.b64encode(data).decode("ascii")
    result = _engine(
        "POST",
        f"/internal/v1/sandboxes/{sandbox_id}/exec",
        {
            "cmd": f"printf %s {encoded} | base64 -d > {shlex.quote(relative)}",
            "timeout_sec": 30,
        },
    )
    if result.get("exit_code") != 0:
        raise ScenarioError(f"sandbox write {relative} failed: {result!r}")


def _sandbox_read(sandbox_id: str, relative: str) -> bytes:
    result = _engine(
        "POST",
        f"/internal/v1/sandboxes/{sandbox_id}/exec",
        {"cmd": f"cat -- {shlex.quote(relative)}", "timeout_sec": 30},
    )
    if result.get("exit_code") != 0:
        raise ScenarioError(f"sandbox read {relative} failed: {result!r}")
    return str(result.get("stdout", "")).encode("utf-8")


def scenario_swarm_gate(run_dir: Path) -> str:
    directory = run_dir / "swarm_gate"
    directory.mkdir(parents=True, exist_ok=True)

    existing_module = _cloud_read_optional("module.py")
    _cloud_write(
        "module.py",
        _MODULE_BASE,
        base_sha256=_sha256(existing_module) if existing_module is not None else None,
    )
    existing_test = _cloud_read_optional("tests/fixture/test_module.py")
    _cloud_write(
        "tests/fixture/test_module.py",
        _FIXTURE_TEST,
        base_sha256=(
            _sha256(existing_test) if existing_test is not None else None
        ),
    )
    _create_checkpoint("swarm-base")
    base_head = _engine_head()

    agents: dict[str, dict[str, Any]] = {}
    for agent_id in ("a", "b", "c"):
        agents[agent_id] = _engine(
            "POST",
            f"/internal/v1/workspaces/{WORKSPACE_ID}/swarm/agents",
            {"agent_id": agent_id},
        )

    sandboxes: dict[str, str] = {}
    for agent_id, agent in agents.items():
        worktree = str(agent["worktree_path"])
        info = _engine(
            "POST",
            "/internal/v1/sandboxes",
            {
                "workspace_id": WORKSPACE_ID,
                "workdir": worktree,
                "ttl_sec": 900,
            },
        )
        sandboxes[agent_id] = str(info["sandbox_id"])

    variants = {"a": _MODULE_A, "b": _MODULE_B, "c": _MODULE_C}
    for agent_id, payload in variants.items():
        _sandbox_write(sandboxes[agent_id], "module.py", payload)
        if _sandbox_read(sandboxes[agent_id], "module.py") != payload:
            raise ScenarioError(f"agent {agent_id} worktree write did not stick")

    merge_a = _engine(
        "POST",
        f"/internal/v1/workspaces/{WORKSPACE_ID}/swarm/merge",
        {"agent_id": "a", "verify_cmd": _VERIFY_CMD},
        timeout=120.0,
    )
    if merge_a.get("status") != "merged":
        raise ScenarioError(f"agent A should merge: {merge_a!r}")
    head_a = _engine_head()

    merge_b = _engine(
        "POST",
        f"/internal/v1/workspaces/{WORKSPACE_ID}/swarm/merge",
        {"agent_id": "b", "verify_cmd": _VERIFY_CMD},
        timeout=120.0,
    )
    if merge_b.get("status") != "verification_failed":
        raise ScenarioError(f"agent B should fail verification: {merge_b!r}")
    head_b = _engine_head()

    merge_c = _engine(
        "POST",
        f"/internal/v1/workspaces/{WORKSPACE_ID}/swarm/merge",
        {"agent_id": "c", "verify_cmd": _VERIFY_CMD},
        timeout=120.0,
    )
    if merge_c.get("status") != "conflict":
        raise ScenarioError(f"agent C should conflict: {merge_c!r}")
    if not merge_c.get("conflict_blocks"):
        raise ScenarioError(f"agent C conflict has no conflict_blocks: {merge_c!r}")
    head_c = _engine_head()

    if head_b != head_a or head_c != head_a:
        raise ScenarioError(
            "non-merged agents moved the target HEAD: "
            f"base={base_head} after_a={head_a} after_b={head_b} after_c={head_c}"
        )

    _write_json(
        directory / "merges.json",
        {
            "base_head": base_head,
            "merge_a": merge_a,
            "merge_b": merge_b,
            "merge_c": merge_c,
            "heads": {"after_a": head_a, "after_b": head_b, "after_c": head_c},
            "agents": agents,
            "sandboxes": sandboxes,
        },
    )
    _write_text(directory / "module-after-merge.py", _cloud_read("module.py").decode("utf-8", "replace"))
    return (
        f"A=merged, B=verification_failed, C=conflict "
        f"({','.join(merge_c.get('conflict_files') or [])}); HEAD stayed {head_a[:12]}"
    )


# --------------------------------------------------------------------------
# Scenario 4: barge-in rewind + deterministic replay
# --------------------------------------------------------------------------


def scenario_interrupt_replay(run_dir: Path) -> str:
    directory = run_dir / "interrupt_replay"
    directory.mkdir(parents=True, exist_ok=True)

    initial_head = _engine_head()
    run = _start_run("interrupt showcase: rewind at step 3 and replay")
    run_id = str(run["run_id"])
    trace_id = str(run["trace_id"])
    _wait_for_step_in_flight(run_id, 3)

    checkpoint_commit = _checkpoint_commit("call-mock-step-2")

    containers = _container_ids(f"omniharness.workspace_id={WORKSPACE_ID}")
    before: dict[str, list[str]] = {
        container_id: _sleep_processes(container_id) for container_id in containers
    }
    old_pids: dict[str, list[int]] = {}
    for container_id, lines in before.items():
        pids = [
            int(line.split()[0])
            for line in lines
            if line.split() and line.split()[0].isdigit()
        ]
        old_pids[container_id] = pids
    old_starttimes = {
        container_id: _pid_starttimes(container_id, pids)
        for container_id, pids in old_pids.items()
    }
    if not any(old_starttimes.values()):
        raise ScenarioError(
            "step 3 reached EXECUTING_TOOL but no live sleep 5 was captured "
            f"before the interrupt: {before!r}"
        )

    outcome = _control(
        "POST",
        f"/api/v1/runs/{run_id}/interrupt",
        {
            "instruction": "回到第 2 步重新做",
            "source": "text",
            "mode": "REWIND_AND_BRANCH",
            "target_step_id": "call-mock-step-2",
        },
        timeout=60.0,
    )
    if outcome.get("status") != "applied":
        raise ScenarioError(f"interrupt was not applied: {outcome!r}")
    if outcome.get("action") != "rewind_and_branch" or not outcome.get("branch"):
        raise ScenarioError(f"interrupt did not rewind/branch: {outcome!r}")
    branch = str(outcome["branch"])
    if _branch_commit(branch) != checkpoint_commit:
        raise ScenarioError(
            f"rewind branch {branch!r} does not point at checkpoint {checkpoint_commit}"
        )

    # The interrupted process must be gone.  A *new* `sleep 5` is expected
    # almost immediately because the rewound step 3 is re-executed, so the
    # assertion is identity-based (PID + starttime), not "no sleep exists".
    def old_process_gone() -> bool:
        for container_id, identities in old_starttimes.items():
            current = _pid_starttimes(container_id, list(identities))
            for pid, start in identities.items():
                if current.get(pid) == start:
                    return False
        return True

    _wait_until(
        old_process_gone,
        timeout=10.0,
        interval=0.1,
        description="interrupted sleep process group to exit",
    )
    after = {
        container_id: _sleep_processes(container_id)
        for container_id in containers
    }
    # Diagnostic snapshot only; the post-rewind replay may legitimately be
    # back inside its own `sleep 5` here.
    alive = {
        container_id: [
            pid
            for pid, start in _pid_starttimes(
                container_id, old_pids.get(container_id, [])
            ).items()
            if old_starttimes.get(container_id, {}).get(pid) == start
        ]
        for container_id in containers
    }

    def interrupt_span() -> dict[str, Any] | None:
        for span in _disk_spans(trace_id):
            payload = span.get("input") or {}
            if (
                span.get("type") == "INTERRUPT"
                and payload.get("workspace_commit") == checkpoint_commit
                and payload.get("branch") == branch
            ):
                return span
        return None

    span = _wait_until(
        interrupt_span,
        timeout=15.0,
        description="INTERRUPT span on disk matching the rewind checkpoint",
    )

    def api_has_interrupt() -> bool:
        tree = _run_trace(run_id)["tree"]
        return any(span_.get("type") == "INTERRUPT" for span_ in _flatten(tree))

    _wait_until(
        api_has_interrupt,
        timeout=15.0,
        description="control trace tree to expose INTERRUPT",
    )

    final_status = _wait_until(
        lambda: (status := _run_status(run_id)) in ("COMPLETED", "FAILED") and status,
        timeout=60.0,
        interval=0.1,
        description="interrupted run to finish",
    )
    if final_status != "COMPLETED":
        raise ScenarioError(f"interrupted run ended {final_status}, expected COMPLETED")

    branches = _rewind_branches()
    if branch not in branches:
        raise ScenarioError(f"rewind branch {branch!r} missing from {branches!r}")

    report = _control(
        "POST",
        f"/api/v1/runs/{run_id}/replay",
        {"mode": "DETERMINISTIC_MOCK", "llm_mode": "recorded"},
        timeout=120.0,
    )
    if report.get("status") != "ok" or report.get("final_state") != "COMPLETED":
        raise ScenarioError(f"deterministic replay failed: {report!r}")

    _save_trace(directory, run_id, trace_id)
    _write_json(
        directory / "interrupt.json",
        {
            "run_id": run_id,
            "trace_id": trace_id,
            "initial_head": initial_head,
            "checkpoint_commit": checkpoint_commit,
            "outcome": outcome,
            "interrupt_span": span,
            "sleep_before": before,
            "sleep_after": after,
            "old_pids_alive_after": alive,
            "final_status": final_status,
            "rewind_branches": branches,
            "replay": report,
        },
    )
    return (
        f"branch={branch}; checkpoint={checkpoint_commit[:12]}; "
        f"old sleep killed; final=COMPLETED; replay=ok {report.get('duration_ms')}ms"
    )


# --------------------------------------------------------------------------
# Runner
# --------------------------------------------------------------------------


@dataclass
class Result:
    name: str
    passed: bool
    duration_ms: int
    detail: str


_SCENARIOS: dict[str, Callable[[Path], str]] = {
    "sync": scenario_sync,
    "offline_conflict": scenario_offline_conflict,
    "swarm_gate": scenario_swarm_gate,
    "interrupt_replay": scenario_interrupt_replay,
}


def _preflight() -> None:
    checks = (
        ("control", CONTROL_URL + "/health", {"Authorization": f"Bearer {CONTROL_TOKEN}"}),
        ("engine", ENGINE_URL + "/health", {"Authorization": f"Bearer {ENGINE_TOKEN}"}),
        ("mock-llm", MOCK_LLM_URL + "/health", None),
        ("toxiproxy", TOXIPROXY_URL + "/version", None),
    )
    for name, url, headers in checks:
        request = urllib.request.Request(url, headers=headers or {})
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                payload = json.loads(response.read() or b"{}")
        except Exception as exc:  # noqa: BLE001 - preflight reports everything
            raise ScenarioError(
                f"preflight {name} failed at {url}: {exc}; "
                "run docker compose -f tests/chaos/docker-compose.showcase.yml up -d --build --wait"
            ) from exc
        if name == "engine" and payload.get("status") != "ok":
            raise ScenarioError(f"engine unhealthy: {payload!r}")
    _toxiproxy("POST", "/proxies/sync", {"enabled": True})


def main(argv: list[str] | None = None) -> int:
    del argv
    global _BUDGET
    _BUDGET = Budget(TOTAL_BUDGET_SEC)

    started = time.monotonic()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir = ARTIFACTS_DIR / stamp
    run_dir.mkdir(parents=True, exist_ok=True)

    _print(f"OmniHarness P5 showcase · artifacts: {run_dir}")

    results: list[Result] = []
    try:
        _preflight()
    except ScenarioError as exc:
        _panel("PREFLIGHT FAILED", str(exc), ok=False)
        _write_json(run_dir / "preflight-error.json", {"error": str(exc)})
        return 1

    for index, name in enumerate(SCENARIO_ORDER, start=1):
        # A failed scenario may leave its run active; the next scenario must
        # own the demo-ws lease instead of colliding with it.
        _cancel_active_runs()
        scenario_started = time.monotonic()
        try:
            detail = _SCENARIOS[name](run_dir)
            passed = True
        except ScenarioError as exc:
            detail = str(exc)
            passed = False
        except Exception as exc:  # noqa: BLE001 - record unexpected failures
            detail = f"{type(exc).__name__}: {exc}"
            passed = False
        duration_ms = int((time.monotonic() - scenario_started) * 1000)
        results.append(Result(name, passed, duration_ms, detail))
        title = f"Scenario {index}/4 · {name} · {'PASS' if passed else 'FAIL'}"
        _panel(
            title,
            f"{detail}\nartifacts: {run_dir / name}\nduration: {duration_ms / 1000:.2f}s",
            ok=passed,
        )
        _write_json(
            run_dir / "results.json",
            {
                "results": [
                    {
                        "scenario": result.name,
                        "result": "PASS" if result.passed else "FAIL",
                        "duration_ms": result.duration_ms,
                        "detail": result.detail,
                    }
                    for result in results
                ]
            },
        )

    total_ms = int((time.monotonic() - started) * 1000)
    passed = sum(1 for result in results if result.passed)
    rows = [
        (
            result.name,
            "PASS" if result.passed else "FAIL",
            f"{result.duration_ms / 1000:.2f}s",
        )
        for result in results
    ]
    _table(rows, total_ms)

    if passed != len(SCENARIO_ORDER):
        _print(
            f"RESULT: {passed}/4 PASS — exit 1 "
            f"(budget {TOTAL_BUDGET_SEC}s, elapsed {total_ms / 1000:.2f}s)"
        )
        sys.exit(1)
    if total_ms > TOTAL_BUDGET_SEC * 1000:
        _print(
            f"RESULT: content passed but exceeded the {TOTAL_BUDGET_SEC}s budget "
            f"({total_ms / 1000:.2f}s) — exit 1"
        )
        sys.exit(1)
    _print(
        f"RESULT: 4/4 PASS in {total_ms / 1000:.2f}s "
        f"(budget {TOTAL_BUDGET_SEC}s) — exit 0"
    )
    sys.exit(0)


if __name__ == "__main__":
    main()
