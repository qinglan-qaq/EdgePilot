"""离线打包脚本必须白名单复制 docker 配置，且绝不打包 .env/本地密钥。"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts/offline_pack.sh"


def _script() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def test_offline_pack_no_longer_copies_whole_docker_tree():
    text = _script()
    assert 'cp -R "$REPO_ROOT/docker" "$OUT_DIR/docker"' not in text


def test_offline_pack_whitelist_covers_runtime_config_and_excludes_env():
    text = _script()
    match = re.search(r"DOCKER_WHITELIST=\((.*?)\)", text, re.S)
    assert match, "DOCKER_WHITELIST array missing"
    entries = [
        line.strip().strip('"')
        for line in match.group(1).splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert "docker/compose/.env.example" in entries
    assert "docker/compose/.env" not in entries
    assert all(not entry.endswith("/.env") and "/secrets/" not in entry for entry in entries)
    required = {
        "docker/compose/docker-compose.yml",
        "docker/compose/docker-compose.observability.yml",
        "docker/compose/.env.example",
        "docker/mosquitto/mosquitto.conf",
        "docker/mosquitto/entrypoint.sh",
        "docker/observability/prometheus.yml",
        "docker/postgres/init/01-create-test-db.sql",
    }
    assert required.issubset(set(entries))
    for entry in entries:
        assert (ROOT / entry).is_file(), entry


def test_offline_pack_rejects_secret_like_paths():
    text = _script()
    assert "copy_whitelisted" in text
    assert ".env" in text and "secrets" in text


def test_offline_pack_vision_addon_is_opt_in_and_keeps_core_light():
    text = _script()
    core = re.search(r"CORE_IMAGES=\((.*?)\)", text, re.S)
    assert core, "CORE_IMAGES array missing"
    assert "edgepilot-vision:local" not in core.group(1)
    assert 'VISION_IMAGE="edgepilot-vision:local"' in text
    assert "--vision)" in text
    assert "--vision-weights" in text
    assert "vision-service/weights/yolo11n.pt" in text
    assert '"vision_addon"' in text
    # 权重必须由 --vision 显式加入，不能进入默认白名单复制。
    assert "vision-service/weights" not in re.search(
        r"DOCKER_WHITELIST=\((.*?)\)", text, re.S
    ).group(1)
