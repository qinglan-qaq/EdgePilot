"""Contract tests for the P5 showcase stack (spec §10.4, Task 8).

The tests parse the compose file and exercise the mock LLM and the production
control app directly.  They never start a container or open a network socket,
so they can run in any CI environment.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import yaml
from fastapi.testclient import TestClient

import harness_control.production as production
from harness_control.app import _status_for as control_status_for
from workspace.models import HarnessError

CHAOS_DIR = Path(__file__).resolve().parent
OMNIHARNESS_DIR = CHAOS_DIR.parent.parent
COMPOSE_PATH = CHAOS_DIR / "docker-compose.showcase.yml"

REQUIRED_SERVICES = {
    "sandbox-image",
    "workspace-engine",
    "docker-proxy",
    "harness-control",
    "edge-daemon",
    "toxiproxy",
    "toxiproxy-init",
    "mock-llm",
    "egress-proxy",
    "web",
}


def _compose() -> dict[str, Any]:
    return yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))


def _services() -> dict[str, Any]:
    return _compose()["services"]


def _ports(service: dict[str, Any]) -> set[str]:
    return {str(port) for port in service.get("ports", [])}


def _env(service: dict[str, Any]) -> dict[str, str]:
    environment = service.get("environment") or {}
    if isinstance(environment, list):
        return {
            item.split("=", 1)[0]: item.split("=", 1)[1]
            for item in environment
            if "=" in item
        }
    return {str(key): str(value) for key, value in environment.items()}


_INTERPOLATION = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*):-([^}]*)\}$")


def _resolved_env(value: str) -> str:
    """Resolve compose ``${VAR:-default}`` without requiring the Docker CLI."""
    match = _INTERPOLATION.fullmatch(value)
    if match is None:
        return value
    return os.environ.get(match.group(1), match.group(2))


def test_compose_declares_showcase_services_ports_and_volumes() -> None:
    compose = _compose()
    services = compose["services"]

    assert compose["name"] == "omniharness-showcase"
    assert REQUIRED_SERVICES <= set(services)

    assert "127.0.0.1:8101:8101" in _ports(services["workspace-engine"])
    assert "127.0.0.1:8100:8100" in _ports(services["harness-control"])
    assert "127.0.0.1:8102:8102" in _ports(services["mock-llm"])
    assert not _ports(services["docker-proxy"])
    assert {"127.0.0.1:8474:8474", "127.0.0.1:8666:8666"} <= _ports(
        services["toxiproxy"]
    )
    assert "127.0.0.1:8888:8888" in _ports(services["egress-proxy"])
    assert "127.0.0.1:5173:5173" in _ports(services["web"])

    volumes = compose["volumes"]
    for name in (
        "workspace_data",
        "harness_meta",
        "state_data",
        "local_data",
        "edge_db",
    ):
        assert name in volumes
    # Snapshots and sandboxes reference this exact physical volume name.
    assert volumes["workspace_data"]["name"] == "workspace_data"

    control_volumes = set(services["harness-control"]["volumes"])
    assert "state_data:/data/state" in control_volumes
    assert "workspace_data:/data/workspaces:ro" in control_volumes


def test_build_contexts_are_relative_to_the_compose_file() -> None:
    for name, service in _services().items():
        build = service.get("build")
        if build is None:
            continue
        if isinstance(build, str):
            build = {"context": build}
        context = (CHAOS_DIR / build.get("context", ".")).resolve()
        assert context.is_dir(), f"{name} build context is missing: {context}"
        dockerfile = build.get("dockerfile")
        if dockerfile:
            assert (context / dockerfile).is_file(), (
                f"{name} Dockerfile is missing: {context / dockerfile}"
            )


def test_sandbox_image_is_built_before_the_engine_starts() -> None:
    services = _services()
    sandbox = services["sandbox-image"]

    assert sandbox["image"] == "omniharness/workspace:local"
    assert sandbox["build"]["dockerfile"] == "workspace/Dockerfile.workspace"
    assert sandbox["entrypoint"] == ["true"]
    assert sandbox["restart"] == "no"

    engine_dependencies = services["workspace-engine"]["depends_on"]
    assert engine_dependencies["sandbox-image"]["condition"] == (
        "service_completed_successfully"
    )
    assert engine_dependencies["docker-proxy"]["condition"] == (
        "service_started"
    )


def test_sandbox_image_has_a_long_running_default_command() -> None:
    # Sandboxes are exec targets, not one-shot containers.  The python base
    # image's default CMD would exit as soon as stdin closes, making every
    # SandboxManager.start() readiness probe fail with "container not running".
    dockerfile = CHAOS_DIR.parent.parent / "workspace" / "Dockerfile.workspace"
    text = dockerfile.read_text(encoding="utf-8")

    assert 'CMD ["sleep", "infinity"]' in text
    # tini is PID 1 so interrupted exec children are reaped instead of staying
    # zombies under `sleep infinity`.
    assert "tini" in text
    assert 'ENTRYPOINT ["/usr/bin/tini", "--"]' in text


def _run_lines_before_user(dockerfile: Path, user_instruction: str) -> list[str]:
    text = dockerfile.read_text(encoding="utf-8")
    before_user = text.partition(user_instruction)[0]
    assert before_user != text, f"{dockerfile} must declare {user_instruction!r}"
    # Join backslash continuations so a multi-line RUN is one instruction.
    joined = before_user.replace("\\\n", " ")
    return [
        line.strip()
        for line in joined.splitlines()
        if line.strip().startswith("RUN ")
    ]


def test_edge_daemon_owns_the_local_mount_before_dropping_privileges() -> None:
    run_lines = _run_lines_before_user(
        OMNIHARNESS_DIR / "cmd/edge-daemon/Dockerfile", "USER harness"
    )
    local_lines = [line for line in run_lines if "/data/local" in line]

    assert local_lines, "edge-daemon must create /data/local before USER"
    assert any("mkdir" in line for line in local_lines)
    assert any("chown" in line for line in local_lines)

    daemon_volumes = set(_services()["edge-daemon"]["volumes"])
    assert "local_data:/data/local" in daemon_volumes


def test_harness_exec_line_endings_are_normalized_in_the_image() -> None:
    """A CRLF checkout must not produce a broken sandbox exec helper.

    Git on Windows can materialise ``workspace/assets/harness-exec`` with CRLF
    while the committed blob is LF.  Docker copies the working tree, so the
    kernel then rejects the ``#!/bin/sh\\r`` shebang and every sandbox exec
    exits 255.  The image build must normalise the copied script itself.
    """
    dockerfile = OMNIHARNESS_DIR / "workspace/Dockerfile.workspace"
    text = dockerfile.read_text(encoding="utf-8")

    assert "/usr/local/bin/harness-exec" in text
    assert "sed -i 's/\\r$//' /usr/local/bin/harness-exec" in text, (
        "Dockerfile.workspace must strip CR from harness-exec"
    )


def test_workspace_engine_owns_both_mounted_data_paths() -> None:
    dockerfile = OMNIHARNESS_DIR / "workspace/Dockerfile.engine"
    run_lines = _run_lines_before_user(dockerfile, "USER 10001:10001")
    data_lines = [
        line
        for line in run_lines
        if "/data/workspaces" in line or "/data/harness_meta" in line
    ]

    assert any("/data/workspaces" in line for line in data_lines)
    assert any("/data/harness_meta" in line for line in data_lines)
    assert any("chown" in line for line in data_lines)


def test_edge_daemon_waits_for_toxiproxy_init_and_uses_proxy_url() -> None:
    services = _services()
    daemon = services["edge-daemon"]
    command = [str(argument) for argument in daemon["command"]]

    assert "--workspace-id=demo-ws" in command
    assert "--local-dir=/data/local" in command
    assert "--db=/data/edge/.harness_sync.db" in command
    assert "ws://toxiproxy:8666/ws/sync/demo-ws" in " ".join(command)
    assert daemon["build"]["context"] == "../../cmd/edge-daemon"
    assert daemon["build"]["dockerfile"] == "Dockerfile"
    assert daemon["depends_on"]["toxiproxy-init"]["condition"] == (
        "service_completed_successfully"
    )


def test_control_healthcheck_and_init_dependency_conditions() -> None:
    services = _services()
    control = services["harness-control"]
    init = services["toxiproxy-init"]

    healthcheck_test = control["healthcheck"]["test"]
    assert healthcheck_test[:2] == ["CMD", "python"]
    assert "http://localhost:8100/health" in healthcheck_test[-1]
    assert control["healthcheck"]["retries"] >= 1

    assert init["depends_on"]["toxiproxy"]["condition"] == "service_started"
    assert init["depends_on"]["harness-control"]["condition"] == (
        "service_healthy"
    )
    assert init["restart"] == "no"
    assert init["volumes"] == ["./toxiproxy-init.sh:/init.sh:ro"]
    assert init["entrypoint"] == ["/bin/sh", "/init.sh"]

    dependencies = control["depends_on"]
    assert dependencies["workspace-engine"]["condition"] == "service_healthy"
    assert dependencies["mock-llm"]["condition"] == "service_healthy"
    mock = services["mock-llm"]
    assert mock["healthcheck"]["test"][:2] == ["CMD", "python"]
    assert "http://localhost:8102/health" in mock["healthcheck"]["test"][-1]
    # The Docker API must stay on the compose network; publishing 2375 would
    # allow any host process to create/exec containers without auth.
    assert "ports" not in services["docker-proxy"]


def test_docker_proxy_preserves_hijacked_exec_streams() -> None:
    """The proxy must splice TCP, not re-frame HTTP.

    docker-py sends ``Connection: Upgrade`` for ``exec_start`` while the
    daemon answers with a chunked 200 raw-stream.  An HTTP proxy re-chunks
    that body, so docker-py's raw-socket frame reader sees chunk headers
    instead of Docker frames: stdout/stderr vanish and each exec burns a 10s
    keep-alive timeout.  The showcase proxy is a byte-for-byte TCP splice on
    the compose-internal network and publishes no host port.
    """
    proxy = _services()["docker-proxy"]
    assert proxy["build"] == {
        "context": ".",
        "dockerfile": "Dockerfile.dockerproxy",
    }
    assert "ports" not in proxy

    dockerfile = CHAOS_DIR / "Dockerfile.dockerproxy"
    text = dockerfile.read_text(encoding="utf-8")
    assert "docker_proxy.go" in text
    assert "/var/run/docker.sock" not in text  # mounted by compose, not baked

    source = (CHAOS_DIR / "docker_proxy.go").read_text(encoding="utf-8")
    assert 'net.Dial("unix", upstreamPath)' in source
    assert "io.Copy" in source


def test_sync_token_is_identical_on_control_and_daemon() -> None:
    services = _services()
    control_env = _env(services["harness-control"])
    daemon_env = _env(services["edge-daemon"])

    token = _resolved_env(control_env["HARNESS_SYNC_TOKEN"])
    assert token
    assert token == _resolved_env(daemon_env["HARNESS_SYNC_TOKEN"])
    assert token != "HARNESS_SYNC_TOKEN"
    assert control_env["HARNESS_SYNC_DB"] == "/data/state/sync.db"

    control_token = _resolved_env(control_env["HARNESS_CONTROL_TOKEN"])
    assert control_token
    assert control_token != "HARNESS_CONTROL_TOKEN"
    assert control_token != token

    # The showcase must authenticate the sync channel, not opt out of auth.
    assert "HARNESS_ALLOW_INSECURE" not in control_env
    assert "HARNESS_ALLOW_INSECURE" not in daemon_env

    daemon_command = " ".join(str(part) for part in services["edge-daemon"]["command"])
    assert "--token=" not in daemon_command


def test_optional_profiles_and_egress_allowlist() -> None:
    services = _services()

    assert services["egress-proxy"]["profiles"] == ["egress"]
    assert services["web"]["profiles"] == ["web"]
    assert services["egress-proxy"]["image"] == "vimagick/tinyproxy:latest"
    assert services["egress-proxy"]["volumes"] == [
        "./tinyproxy.conf:/etc/tinyproxy/tinyproxy.conf:ro",
        "./tinyproxy.filter:/etc/tinyproxy/filter:ro",
    ]

    config = (CHAOS_DIR / "tinyproxy.conf").read_text(encoding="utf-8")
    assert "Filter \"/etc/tinyproxy/filter\"" in config
    assert "FilterDefaultDeny Yes" in config
    # Allow/Deny in tinyproxy are client ACLs and must not be used as a
    # destination allowlist.
    assert not re.search(r"^Allow ", config, re.MULTILINE)

    allowlist = (CHAOS_DIR / "tinyproxy.filter").read_text(encoding="utf-8")
    assert "^api\\.openai\\.com$" in allowlist
    assert "^api\\.anthropic\\.com$" in allowlist

    # The web profile must point at a real Vite image, not the API image.
    web = services["web"]
    web_context = (CHAOS_DIR / web["build"]["context"]).resolve()
    assert (web_context / web["build"]["dockerfile"]).is_file()


def test_toxiproxy_init_is_idempotent_and_waits_for_health() -> None:
    script = (CHAOS_DIR / "toxiproxy-init.sh").read_text(encoding="utf-8")

    assert script.startswith("#!/bin/sh")
    assert "set -eu" in script
    assert "/version" in script
    assert "/health" in script
    assert "harness-control:8100" in script
    assert "0.0.0.0:8666" in script
    assert "200|201|409" in script
    assert '"enabled":true' in script


def _load_mock_llm():
    path = CHAOS_DIR / "mock_llm.py"
    spec = importlib.util.spec_from_file_location("showcase_mock_llm", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _completion(
    client: TestClient, messages: list[dict[str, Any]]
) -> dict[str, Any]:
    response = client.post(
        "/v1/chat/completions",
        json={"model": "mock-llm", "messages": messages},
    )
    assert response.status_code == 200
    return response.json()


def _append_tool_result(
    messages: list[dict[str, Any]], message: dict[str, Any]
) -> None:
    messages.append(
        {
            "role": "assistant",
            "content": message.get("content"),
            "tool_calls": message["tool_calls"],
        }
    )
    for call in message["tool_calls"]:
        messages.append(
            {
                "role": "tool",
                "tool_call_id": call["id"],
                "content": '{"ok": true}',
            }
        )


def test_mock_llm_returns_the_deterministic_tool_script() -> None:
    mock_llm = _load_mock_llm()
    client = TestClient(mock_llm.app)

    assert client.get("/health").json()["status"] == "ok"

    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "run the showcase"}
    ]
    calls: list[tuple[str, dict[str, Any], str, str]] = []
    final: dict[str, Any] | None = None

    for _ in range(6):
        body = _completion(client, messages)
        usage = body["usage"]
        assert isinstance(usage["prompt_tokens"], int)
        assert isinstance(usage["completion_tokens"], int)
        assert usage["total_tokens"] == (
            usage["prompt_tokens"] + usage["completion_tokens"]
        )

        choice = body["choices"][0]
        message = choice["message"]
        if not message.get("tool_calls"):
            final = body
            assert choice["finish_reason"] == "stop"
            assert message["content"]
            break

        assert choice["finish_reason"] == "tool_calls"
        call = message["tool_calls"][0]
        assert call["type"] == "function"
        arguments = json.loads(call["function"]["arguments"])
        calls.append(
            (
                call["function"]["name"],
                arguments,
                call["id"],
                body["id"],
            )
        )
        _append_tool_result(messages, message)

    assert final is not None
    assert [name for name, _, _, _ in calls] == [
        "harness.exec",
        "harness.write_file",
        "harness.exec",
        "harness.read_file",
    ]
    assert "step-1" in calls[0][1]["cmd"]
    assert calls[1][1]["path"] == "notes/step-2.txt"
    assert calls[1][1]["content"]
    assert "sleep 5" in calls[2][1]["cmd"]
    assert calls[3][1]["path"] == "notes/step-2.txt"
    assert len({call_id for _, _, call_id, _ in calls}) == 4
    assert len({body_id for _, _, _, body_id in calls}) == 4


def test_mock_llm_is_replayable_and_isolated_per_conversation() -> None:
    mock_llm = _load_mock_llm()
    client = TestClient(mock_llm.app)
    first_user = [{"role": "user", "content": "run"}]

    first = _completion(client, first_user)
    replay = _completion(client, first_user)
    assert first == replay

    # Advance conversation A while conversation B stays at step 1.
    conversation_a = list(first_user)
    _append_tool_result(conversation_a, first["choices"][0]["message"])
    step_two_a = _completion(client, conversation_a)
    step_one_b = _completion(client, first_user)

    assert step_two_a["choices"][0]["message"]["tool_calls"][0]["function"][
        "name"
    ] == "harness.write_file"
    assert step_one_b["choices"][0]["message"]["tool_calls"][0]["function"][
        "name"
    ] == "harness.exec"


def _production_app(monkeypatch, tmp_path):
    monkeypatch.setenv("HARNESS_ENGINE_URL", "http://engine")
    monkeypatch.setenv("HARNESS_ENGINE_TOKEN", "engine-token")
    monkeypatch.setenv("HARNESS_TRACE_ROOT", str(tmp_path / "traces"))
    monkeypatch.setenv("HARNESS_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("HARNESS_SYNC_DB", str(tmp_path / "sync.db"))
    monkeypatch.setenv("HARNESS_SYNC_TOKEN", "sync-token")
    monkeypatch.delenv("HARNESS_ALLOW_INSECURE", raising=False)
    monkeypatch.setattr(production, "_STORE", None)
    monkeypatch.setattr(production, "_RECORDER", None)
    return production.create_production_app()


def _iter_routes(routes):
    for route in routes:
        nested = getattr(route, "routes", None)
        if nested:
            yield from _iter_routes(nested)
        else:
            yield route


def test_production_app_mounts_control_health_and_sync_websocket(
    monkeypatch, tmp_path
) -> None:
    app = _production_app(monkeypatch, tmp_path)
    paths = {
        getattr(route, "path", None): route.__class__.__name__
        for route in _iter_routes(app.routes)
    }

    assert paths.get("/health") == "APIRoute"
    assert paths.get("/ws/sync/{workspace_id}") == "APIWebSocketRoute"

    client = TestClient(app)
    assert client.get("/health").json() == {"status": "ok"}

    assert str(app.state.sync_store.path) == str(tmp_path / "sync.db")
    assert app.state.sync_token == "sync-token"


def test_cohosted_sync_errors_keep_sync_status_mapping(
    monkeypatch, tmp_path
) -> None:
    app = _production_app(monkeypatch, tmp_path)

    def raise_missing(*args, **kwargs):
        raise HarnessError("file_not_found", "missing from the sync index")

    monkeypatch.setattr(
        app.state.sync_store, "resolve_conflict", raise_missing
    )
    client = TestClient(app)
    response = client.post(
        "/internal/conflicts/demo-ws/event-1/resolve",
        headers={"Authorization": "Bearer sync-token"},
    )

    assert response.status_code == 404
    assert response.json()["code"] == "file_not_found"
    # Control-only unknown codes keep their existing 409 fallback.
    assert control_status_for("made_up_control_code") == 409

