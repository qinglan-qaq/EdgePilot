"""Compose 暴露面与基础设施凭据必须安全默认。"""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]


def _load(rel: str) -> dict:
    return yaml.safe_load((ROOT / rel).read_text(encoding="utf-8"))


def test_infrastructure_ports_bind_loopback_only():
    doc = _load("docker/compose/docker-compose.yml")
    for service in ("postgres", "redis", "rabbitmq", "mosquitto"):
        ports = doc["services"][service].get("ports", [])
        assert ports, service
        for mapping in ports:
            assert str(mapping).startswith("127.0.0.1:"), (service, mapping)
    obs = _load("docker/compose/docker-compose.observability.yml")
    for service in ("prometheus", "grafana"):
        for mapping in obs["services"][service]["ports"]:
            assert str(mapping).startswith("127.0.0.1:"), (service, mapping)


def test_infrastructure_credentials_are_required_env():
    doc = _load("docker/compose/docker-compose.yml")
    pg = doc["services"]["postgres"]["environment"]
    assert pg["POSTGRES_PASSWORD"].startswith("${POSTGRES_PASSWORD:?")
    rabbit = doc["services"]["rabbitmq"]["environment"]
    assert rabbit["RABBITMQ_DEFAULT_PASS"].startswith("${RABBITMQ_DEFAULT_PASS:?")

    for service in ("api", "worker", "scheduler"):
        env = doc["services"][service]["environment"]
        assert "${POSTGRES_PASSWORD:?" in env["DATABASE_URL"], service
        assert "${RABBITMQ_DEFAULT_PASS:?" in env["RABBITMQ_URL"], service


def test_env_example_provides_compose_credentials():
    text = (ROOT / "docker/compose/.env.example").read_text(encoding="utf-8")
    values = {}
    for line in text.splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    for key in (
        "POSTGRES_PASSWORD",
        "RABBITMQ_DEFAULT_PASS",
        "GRAFANA_ADMIN_PASSWORD",
        "METRICS_TOKEN",
        "VISION_SERVICE_TOKEN",
    ):
        assert values.get(key), key


def test_mosquitto_disables_anonymous_and_requires_credentials():
    doc = _load("docker/compose/docker-compose.yml")
    env = doc["services"]["mosquitto"]["environment"]
    assert env["MQTT_USERNAME"].startswith("${MQTT_USERNAME:?")
    assert env["MQTT_PASSWORD"].startswith("${MQTT_PASSWORD:?")
    api_env = doc["services"]["api"]["environment"]
    assert api_env["MQTT_USERNAME"].startswith("${MQTT_USERNAME:?")
    assert api_env["MQTT_PASSWORD"].startswith("${MQTT_PASSWORD:?")

    conf = (ROOT / "docker/mosquitto/mosquitto.conf").read_text(encoding="utf-8")
    assert "allow_anonymous false" in conf
    assert "password_file" in conf
    assert "acl_file" in conf
    script = (ROOT / "docker/mosquitto/entrypoint.sh").read_text(encoding="utf-8")
    assert "mosquitto_passwd" in script
    assert "exec" in script and "mosquitto" in script
