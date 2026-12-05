#!/usr/bin/env python
"""Phase 2 end-to-end: Go daemon + real sync gateway + real workspace-engine.

Scenario (spec §7.4 ``test_disconnect_conflict_is_preserved``):

1. start workspace-engine (uvicorn, temp workspaces root);
2. start the sync gateway (uvicorn, real EngineClient, temp SQLite);
3. build and start the Go daemon behind a TCP proxy;
4. write ``a.py`` and wait until the cloud engine sees it;
5. break the proxy connection, change the local file to ``LOCAL`` and the
   cloud file to ``CLOUD``;
6. restore the proxy;
7. assert ``a.py == CLOUD``, ``a.py.local.conflict == LOCAL``, the gateway has a
   conflict record, and both processes are still alive.

Run from ``OmniHarness``: ``python tests/sync_e2e.py``. Exit code 0 means the
whole scenario passed; it prints the conflict path and revision.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
GO = os.environ.get("GO") or r"C:\Users\DELL\.local\go1.22.12\bin\go.exe"
if not Path(GO).exists():
    found = shutil.which("go")
    if found:
        GO = found

WORKSPACE = "ws1"
ENGINE_TOKEN = "test-engine-token"
SYNC_TOKEN = "test-sync-token"
TIMEOUT = 90.0


def now() -> float:
    return time.monotonic()


def wait_until(description: str, predicate, timeout: float = 30.0):
    deadline = now() + timeout
    last_error: Exception | None = None
    while now() < deadline:
        try:
            value = predicate()
            if value:
                return value
        except Exception as exc:  # polling predicate; retry until the deadline
            last_error = exc
        time.sleep(0.05)
    suffix = f" (last error: {last_error})" if last_error else ""
    raise TimeoutError(f"timed out waiting for {description}{suffix}")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class TCPProxy:
    """A TCP forwarder that can simulate a network cut."""

    def __init__(self, target_host: str, target_port: int) -> None:
        self.target = (target_host, target_port)
        self.online = True
        self.lock = threading.Lock()
        self.sockets: set[socket.socket] = set()
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(16)
        self.port = int(self.listener.getsockname()[1])
        self.thread = threading.Thread(target=self._accept_loop, daemon=True)
        self.thread.start()

    def _accept_loop(self) -> None:
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return
            with self.lock:
                online = self.online
            if not online:
                client.close()
                continue
            try:
                upstream = socket.create_connection(self.target, timeout=5)
            except OSError:
                client.close()
                continue
            with self.lock:
                if not self.online:
                    client.close()
                    upstream.close()
                    continue
                self.sockets.add(client)
                self.sockets.add(upstream)
            threading.Thread(
                target=self._pump, args=(client, upstream), daemon=True
            ).start()
            threading.Thread(
                target=self._pump, args=(upstream, client), daemon=True
            ).start()

    def _pump(self, source: socket.socket, destination: socket.socket) -> None:
        try:
            while True:
                data = source.recv(65536)
                if not data:
                    break
                destination.sendall(data)
        except OSError:
            pass
        finally:
            self._drop(source, destination)

    def _drop(self, *sockets: socket.socket) -> None:
        with self.lock:
            for sock in sockets:
                self.sockets.discard(sock)
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    sock.close()
                except OSError:
                    pass

    def active(self) -> int:
        with self.lock:
            return len(self.sockets) // 2

    def disconnect(self) -> None:
        with self.lock:
            self.online = False
            sockets = list(self.sockets)
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        wait_until("proxy connections to close", lambda: self.active() == 0, 10)

    def reconnect(self) -> None:
        with self.lock:
            self.online = True

    def stop(self) -> None:
        with self.lock:
            self.online = False
            sockets = list(self.sockets)
            self.sockets.clear()
        for sock in sockets:
            try:
                sock.close()
            except OSError:
                pass
        try:
            self.listener.close()
        except OSError:
            pass


def read_tail(path: Path, limit: int = 6000) -> str:
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    return data[-limit:].decode("utf-8", "replace")


def start_process(
    name: str, args: list[str], *, cwd: Path, env: dict[str, str], log_path: Path
) -> subprocess.Popen:
    log = open(log_path, "wb")
    creationflags = 0
    if os.name == "nt":
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP
    proc = subprocess.Popen(
        args,
        cwd=str(cwd),
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
        creationflags=creationflags,
    )
    proc._e2e_log = log  # type: ignore[attr-defined]
    proc._e2e_log_path = log_path  # type: ignore[attr-defined]
    proc._e2e_name = name  # type: ignore[attr-defined]
    return proc


def stop_process(proc: subprocess.Popen | None, *, graceful_signal=None) -> int | None:
    if proc is None:
        return None
    if proc.poll() is not None:
        return proc.returncode
    if graceful_signal is not None and os.name != "nt":
        try:
            proc.send_signal(graceful_signal)
            proc.wait(timeout=10)
        except Exception:
            proc.terminate()
    elif graceful_signal is not None and os.name == "nt":
        try:
            proc.send_signal(signal.CTRL_BREAK_EVENT)
            proc.wait(timeout=10)
        except Exception:
            proc.terminate()
    else:
        proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)
    log = getattr(proc, "_e2e_log", None)
    if log is not None:
        log.close()
    return proc.returncode


def engine_read(client: httpx.Client, engine_url: str) -> bytes:
    response = client.get(
        f"{engine_url}/internal/v1/workspaces/{WORKSPACE}/files",
        params={"path": "a.py"},
        headers={"Authorization": f"Bearer {ENGINE_TOKEN}"},
    )
    if response.status_code == 404:
        raise FileNotFoundError("a.py not in the cloud yet")
    response.raise_for_status()
    return response.content


def engine_write(client: httpx.Client, engine_url: str, content: bytes) -> int:
    digest = sha(content)
    try:
        current = engine_read(client, engine_url)
    except FileNotFoundError:
        base_sha256 = None
    else:
        base_sha256 = sha(current)
    response = client.post(
        f"{engine_url}/internal/v1/workspaces/{WORKSPACE}/files/batch",
        headers={"Authorization": f"Bearer {ENGINE_TOKEN}"},
        json={
            "batch_id": str(uuid.uuid4()),
            "ops": [
                {
                    "op": "UPSERT",
                    "path": "a.py",
                    "sha256": digest,
                    "base_sha256": base_sha256,
                    "patch_or_content": {
                        "kind": "full",
                        "sha256": digest,
                        "data_b64": b64(content),
                    },
                }
            ],
        },
    )
    response.raise_for_status()
    result = response.json()
    if result.get("applied") != 1:
        raise RuntimeError(f"cloud write was not applied: {result}")
    return int(result["revision"])


def main() -> int:
    if not GO or not Path(str(GO)).exists():
        print("SKIP: Go toolchain not found; cannot build edge-daemon", file=sys.stderr)
        return 2

    temp = Path(tempfile.mkdtemp(prefix="omniharness-e2e-"))
    local = temp / "local"
    workspaces = temp / "workspaces"
    local.mkdir()
    workspaces.mkdir()
    logs = temp / "logs"
    logs.mkdir()
    go_dir = ROOT / "cmd" / "edge-daemon"
    daemon_bin = temp / ("edge-daemon.exe" if os.name == "nt" else "edge-daemon")
    db_path = temp / "edge.db"
    gateway_db = temp / "gateway.db"

    engine_proc: subprocess.Popen | None = None
    gateway_proc: subprocess.Popen | None = None
    daemon_proc: subprocess.Popen | None = None
    proxy: TCPProxy | None = None

    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)
    env["PYTHONUNBUFFERED"] = "1"
    if not env.get("GOPROXY"):
        env["GOPROXY"] = "https://goproxy.cn,direct"

    try:
        print(f"[e2e] workspace: {temp}")
        print("[e2e] building edge-daemon")
        build = subprocess.run(
            [str(GO), "build", "-o", str(daemon_bin), "."],
            cwd=str(go_dir),
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
        )
        if build.returncode != 0:
            print(build.stdout, file=sys.stderr)
            print(build.stderr, file=sys.stderr)
            print("SKIP: edge-daemon build failed on this host", file=sys.stderr)
            return 2

        engine_port = free_port()
        gateway_port = free_port()
        engine_url = f"http://127.0.0.1:{engine_port}"
        gateway_url = f"http://127.0.0.1:{gateway_port}"

        engine_env = env.copy()
        engine_env.update(
            HARNESS_ENGINE_TOKEN=ENGINE_TOKEN,
            HARNESS_WORKSPACES_ROOT=str(workspaces),
            HARNESS_META_ROOT=str(temp / "engine_meta"),
        )
        engine_code = (
            "import uvicorn\n"
            f"uvicorn.run('workspace.engine:app', host='127.0.0.1', "
            f"port={engine_port}, lifespan='off', log_level='warning')\n"
        )
        engine_proc = start_process(
            "engine",
            [sys.executable, "-c", engine_code],
            cwd=ROOT,
            env=engine_env,
            log_path=logs / "engine.log",
        )

        with httpx.Client(timeout=10) as client:
            wait_until(
                "workspace-engine health",
                lambda: client.get(
                    f"{engine_url}/health",
                    headers={"Authorization": f"Bearer {ENGINE_TOKEN}"},
                ).status_code
                == 200,
                30,
            )
            print("[e2e] engine ready")

            gateway_env = env.copy()
            gateway_env.update(
                HARNESS_SYNC_TOKEN=SYNC_TOKEN,
                HARNESS_ENGINE_URL=engine_url,
                HARNESS_ENGINE_TOKEN=ENGINE_TOKEN,
                HARNESS_SYNC_DB=str(gateway_db),
                HARNESS_WORKSPACES_ROOT=str(workspaces),
            )
            gateway_code = (
                "import uvicorn\n"
                f"uvicorn.run('workspace.sync_server:app', host='127.0.0.1', "
                f"port={gateway_port}, log_level='warning')\n"
            )
            gateway_proc = start_process(
                "gateway",
                [sys.executable, "-c", gateway_code],
                cwd=ROOT,
                env=gateway_env,
                log_path=logs / "gateway.log",
            )
            wait_until(
                "sync gateway health",
                lambda: client.get(f"{gateway_url}/health").status_code == 200,
                30,
            )
            print("[e2e] gateway ready")

            proxy = TCPProxy("127.0.0.1", gateway_port)
            print(f"[e2e] proxy on {proxy.port}")

            daemon_proc = start_process(
                "daemon",
                [
                    str(daemon_bin),
                    "--workspace-id",
                    WORKSPACE,
                    "--local-dir",
                    str(local),
                    "--cloud-ws-url",
                    f"ws://127.0.0.1:{proxy.port}/ws/sync/{WORKSPACE}",
                    "--token",
                    SYNC_TOKEN,
                    "--db",
                    str(db_path),
                    "--debounce-ms",
                    "100",
                ],
                cwd=temp,
                env=env,
                log_path=logs / "daemon.log",
            )

            initial = b"print('initial')\n"
            (local / "a.py").write_bytes(initial)
            wait_until(
                "initial upload to the cloud",
                lambda: engine_read(client, engine_url) == initial,
                60,
            )
            print("[e2e] initial upload visible in the cloud")

            proxy.disconnect()
            wait_until("network cut", lambda: proxy.active() == 0, 10)
            print("[e2e] network disconnected")

            before = db_path.stat().st_mtime_ns if db_path.exists() else 0
            local_version = b"print('LOCAL')\n"
            cloud_version = b"print('CLOUD')\n"
            (local / "a.py").write_bytes(local_version)
            # Wait until the WAL observed the offline edit (bbolt transaction),
            # not for the network: this proves the change was made while cut.
            wait_until(
                "offline edit to enter the WAL",
                lambda: db_path.exists() and db_path.stat().st_mtime_ns != before,
                10,
            )
            cloud_revision = engine_write(client, engine_url, cloud_version)
            notify = client.post(
                f"{gateway_url}/internal/notify_cloud_change",
                headers={"Authorization": f"Bearer {SYNC_TOKEN}"},
                json={"workspace_id": WORKSPACE, "changed_paths": ["a.py"]},
            )
            notify.raise_for_status()
            print(f"[e2e] cloud changed to CLOUD at revision {cloud_revision}")

            proxy.reconnect()
            wait_until(
                "conflict resolution at the edge",
                lambda: (local / "a.py").exists()
                and (local / "a.py").read_bytes() == cloud_version
                and (local / "a.py.local.conflict").exists()
                and (local / "a.py.local.conflict").read_bytes() == local_version,
                90,
            )
            print("[e2e] edge reconciled: a.py=CLOUD, a.py.local.conflict=LOCAL")

            conflicts = wait_until(
                "gateway conflict record",
                lambda: [
                    item
                    for item in client.get(
                        f"{gateway_url}/internal/conflicts/{WORKSPACE}",
                        headers={"Authorization": f"Bearer {SYNC_TOKEN}"},
                    ).json()["conflicts"]
                    if item["path"] == "a.py"
                ],
                30,
            )
            conflict = conflicts[0]
            engine_now = engine_read(client, engine_url)
            assert engine_now == cloud_version, f"engine content is {engine_now!r}"
            assert daemon_proc.poll() is None, "daemon exited during the scenario"
            assert gateway_proc.poll() is None, "gateway exited during the scenario"
            assert engine_proc.poll() is None, "engine exited during the scenario"

            print(
                "CONFLICT path=%s local_conflict_path=%s event_id=%s "
                "remote_revision=%d local_sha=%s remote_sha=%s"
                % (
                    conflict["path"],
                    conflict["local_conflict_path"],
                    conflict["event_id"],
                    cloud_revision,
                    conflict["local_sha256"],
                    conflict["remote_sha256"],
                )
            )
            print("E2E PASS")
            return 0
    except Exception as exc:
        print(f"E2E FAIL: {exc}", file=sys.stderr)
        for name, proc in (
            ("engine", engine_proc),
            ("gateway", gateway_proc),
            ("daemon", daemon_proc),
        ):
            if proc is not None:
                print(f"--- {name} log ---", file=sys.stderr)
                print(
                    read_tail(getattr(proc, "_e2e_log_path", logs / f"{name}.log")),
                    file=sys.stderr,
                )
        return 1
    finally:
        if daemon_proc is not None:
            code = stop_process(daemon_proc, graceful_signal=signal.SIGINT)
            print(f"[e2e] daemon exit code: {code}")
        stop_process(gateway_proc)
        stop_process(engine_proc)
        if proxy is not None:
            proxy.stop()
        shutil.rmtree(temp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
