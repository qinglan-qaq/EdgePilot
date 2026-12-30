"""Compose / Prometheus 与 /metrics 鉴权配置的一致性。"""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]


def test_base_compose_requires_metrics_token_and_vision_token():
    doc = yaml.safe_load(
        (ROOT / "docker/compose/docker-compose.yml").read_text(encoding="utf-8")
    )
    env = doc["services"]["api"]["environment"]
    assert env["METRICS_TOKEN"].startswith("${METRICS_TOKEN:?")
    assert env["VISION_SERVICE_TOKEN"].startswith("${VISION_SERVICE_TOKEN:?")
    vision_env = doc["services"]["vision"]["environment"]
    assert vision_env["VISION_SERVICE_TOKEN"].startswith("${VISION_SERVICE_TOKEN:?")


def test_observability_compose_passes_token_and_scrapes_with_bearer():
    doc = yaml.safe_load(
        (ROOT / "docker/compose/docker-compose.observability.yml").read_text(
            encoding="utf-8"
        )
    )
    prom = doc["services"]["prometheus"]
    assert prom["environment"]["METRICS_TOKEN"].startswith("${METRICS_TOKEN:?")
    assert "$$METRICS_TOKEN" in prom["command"][0]
    assert doc["services"]["grafana"]["environment"]["GF_SECURITY_ADMIN_PASSWORD"].startswith(
        "${GRAFANA_ADMIN_PASSWORD:?"
    )

    prom_cfg = yaml.safe_load(
        (ROOT / "docker/observability/prometheus.yml").read_text(encoding="utf-8")
    )
    scrape = prom_cfg["scrape_configs"][0]
    assert scrape["authorization"]["type"] == "Bearer"
    assert scrape["authorization"]["credentials_file"] == "/tmp/metrics_token"


def test_env_example_provides_non_empty_local_placeholders():
    text = (ROOT / "docker/compose/.env.example").read_text(encoding="utf-8")
    values = {}
    for line in text.splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    assert values["METRICS_TOKEN"]
    assert values["VISION_SERVICE_TOKEN"]
