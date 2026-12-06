"""Fake Docker SDK boundary used by unit tests (§5.11.2 allows this boundary)."""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from typing import Callable

try:
    from docker.errors import APIError, NotFound
except ModuleNotFoundError:  # pragma: no cover
    class NotFound(Exception):  # type: ignore[no-redef]
        pass

    class APIError(Exception):  # type: ignore[no-redef]
        pass


@dataclass
class ExecResponse:
    exit_code: int = 0
    stdout: bytes = b""
    stderr: bytes = b""
    block: bool = False


@dataclass
class ExecRunResult:
    exit_code: int
    output: bytes


@dataclass
class FakeExecRuntime:
    cmd: list[str]
    environment: dict[str, str] | None = None
    workdir: str | None = None
    response: ExecResponse = field(default_factory=ExecResponse)
    started: bool = False
    released: threading.Event = field(default_factory=threading.Event)

    @property
    def exit_code(self) -> int:
        return self.response.exit_code


class FakeStream:
    def __init__(self, runtime: FakeExecRuntime) -> None:
        self.runtime = runtime
        self.closed = False

    def __iter__(self):
        if self.runtime.response.block:
            self.runtime.released.wait(timeout=30)
        out = self.runtime.response.stdout
        err = self.runtime.response.stderr
        if out or err:
            yield (out or None, err or None)

    def close(self) -> None:
        self.closed = True


class FakeApi:
    def __init__(self, docker: "FakeDocker") -> None:
        self.docker = docker

    def exec_create(
        self,
        container_id: str,
        cmd: list[str],
        environment: dict[str, str] | None = None,
        workdir: str | None = None,
    ) -> dict[str, str]:
        exec_id = uuid.uuid4().hex
        if cmd and cmd[0] == "kill":
            self.docker.kills.append(list(cmd))
            for runtime in self.docker.exec_runtimes.values():
                runtime.released.set()
            response = ExecResponse(exit_code=0)
        else:
            response = self.docker.exec_handler(list(cmd), environment or {}, workdir)
        runtime = FakeExecRuntime(
            cmd=list(cmd), environment=environment, workdir=workdir, response=response
        )
        self.docker.exec_runtimes[exec_id] = runtime
        self.docker.exec_creates.append(
            {
                "id": exec_id,
                "container_id": container_id,
                "cmd": list(cmd),
                "environment": environment or {},
                "workdir": workdir,
            }
        )
        return {"Id": exec_id}

    def exec_start(self, exec_id: str, stream: bool = True, demux: bool = True):
        runtime = self.docker.exec_runtimes[exec_id]
        runtime.started = True
        if not stream:
            return runtime.response.stdout
        return FakeStream(runtime)

    def exec_inspect(self, exec_id: str) -> dict[str, int]:
        return {"ExitCode": self.docker.exec_runtimes[exec_id].exit_code}


@dataclass
class FakeContainer:
    labels: dict[str, str]
    image: str
    status: str = "created"
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    client: "FakeDocker | None" = None
    attrs: dict = field(default_factory=lambda: {"Mounts": []})
    fail_start: bool = False

    def start(self) -> None:
        if self.fail_start:
            raise APIError("start failed", response=_FakeResponse(500))
        self.status = "running"

    def stop(self, timeout: int = 10) -> None:
        self.status = "stopped"

    def remove(self, force: bool = False) -> None:
        self.status = "removed"

    def reload(self) -> None:
        return None

    def exec_run(self, cmd, **kwargs) -> ExecRunResult:
        assert self.client is not None
        if cmd == ["true"]:
            return ExecRunResult(exit_code=0, output=b"")
        if cmd and cmd[0] == "cat" and len(cmd) > 1 and str(cmd[1]).endswith(".pgid"):
            return ExecRunResult(exit_code=0, output=b"4242\n")
        if cmd and cmd[0] == "rm":
            return ExecRunResult(exit_code=0, output=b"")
        if cmd and cmd[0] == "sh" and len(cmd) > 2 and "ps -eo" in str(cmd[2]):
            return ExecRunResult(exit_code=0, output=b"")
        response = self.client.exec_handler(list(cmd), {}, None)
        return ExecRunResult(exit_code=response.exit_code, output=response.stdout)


class _FakeResponse:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        self.url = "http://fake-docker"
        self.reason = "fake error"
        self.text = ""


class FakeContainers:
    def __init__(self, docker: "FakeDocker") -> None:
        self.docker = docker
        self.items: dict[str, FakeContainer] = {}
        self.last_create_kwargs: dict | None = None
        self.create_calls: list[dict] = []

    def create(self, **kwargs) -> FakeContainer:
        self.create_calls.append(kwargs)
        self.last_create_kwargs = kwargs
        if self.docker.create_errors:
            raise self.docker.create_errors.pop(0)
        labels = dict(kwargs.get("labels", {}))
        container = FakeContainer(labels=labels, image=kwargs.get("image", ""), client=self.docker)
        container.fail_start = self.docker.fail_next_start
        self.docker.fail_next_start = False
        container.attrs = {
            "Mounts": [
                {"Name": "workspace_data", "Destination": "/data/workspaces"}
            ]
        }
        self.items[container.id] = container
        return container

    def get(self, container_id: str) -> FakeContainer:
        if container_id not in self.items:
            raise NotFound(f"container {container_id} not found")
        return self.items[container_id]

    def list(self, **kwargs) -> list[FakeContainer]:
        return [c for c in self.items.values() if c.status != "removed"]


class FakeVolumes:
    def __init__(self) -> None:
        self.items: dict[str, object] = {}

    def get(self, name: str) -> object:
        if name not in self.items:
            raise NotFound(f"volume {name} not found")
        return self.items[name]

    def create(self, name: str) -> object:
        self.items[name] = object()
        return self.items[name]


def api_error(status_code: int, message: str = "boom") -> APIError:
    return APIError(message, response=_FakeResponse(status_code))


class FakeDocker:
    def __init__(
        self,
        *,
        exec_handler: Callable[[list[str], dict[str, str], str | None], ExecResponse] | None = None,
    ) -> None:
        self.containers = FakeContainers(self)
        self.volumes = FakeVolumes()
        self.api = FakeApi(self)
        self.exec_handler = exec_handler or (
            lambda cmd, env, workdir: ExecResponse()
        )
        self.exec_creates: list[dict] = []
        self.exec_runtimes: dict[str, FakeExecRuntime] = {}
        self.kills: list[list[str]] = []
        self.create_errors: list[BaseException] = []
        self.fail_next_start = False

    def release_all(self) -> None:
        for runtime in self.exec_runtimes.values():
            runtime.released.set()
