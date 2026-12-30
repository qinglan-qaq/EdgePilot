"""Compose 中 api/worker/scheduler 的 LLM 环境变量必须可被 .env 覆盖。"""

from pathlib import Path

import yaml

COMPOSE = Path(__file__).resolve().parents[3] / "docker" / "compose" / "docker-compose.yml"

EXPECTED = {
    "LLM_MODE": "${LLM_MODE:-mock}",
    "LLM_FIXTURE_DIR": "${LLM_FIXTURE_DIR:-demo/fixtures/llm}",
    "DEEPSEEK_API_KEY": "${DEEPSEEK_API_KEY:-}",
    "LLM_BASE_URL": "${LLM_BASE_URL:-https://api.deepseek.com}",
    "LLM_MODEL": "${LLM_MODEL:-deepseek-flash}",
    "LLM_THINKING_DISABLED": "${LLM_THINKING_DISABLED:-true}",
}


def test_compose_llm_env_is_overridable():
    doc = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    for service in ("api", "worker", "scheduler"):
        env = doc["services"][service]["environment"]
        for key, expected in EXPECTED.items():
            assert env.get(key) == expected, (service, key, env.get(key))
