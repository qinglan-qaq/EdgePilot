import pytest

from app.adapters.base import AdapterError
from app.adapters.profile import validate_profile

OK = {
    "schema_version": 1, "protocol": "rtsp", "endpoint": "rtsp://10.0.0.2/main",
    "capabilities": ["device.health", "video.frame"],
    "params": {"probe_timeout_ms": 5000},
    "points": [],
}


def test_valid_profile_is_normalised():
    p = validate_profile(OK)
    assert p.protocol == "rtsp"
    assert p.capabilities == frozenset({"device.health", "video.frame"})


def test_missing_schema_version_is_rejected():
    with pytest.raises(AdapterError) as exc:
        validate_profile({k: v for k, v in OK.items() if k != "schema_version"})
    assert exc.value.code == "profile_invalid"
    assert "schema_version" in exc.value.message


@pytest.mark.parametrize("endpoint", [
    "rtsp://user:pass@10.0.0.2/main",
    "user:pass@10.0.0.2",
    "rtsp://h/main?password=x",
])
def test_credentials_in_endpoint_are_rejected(endpoint):
    with pytest.raises(AdapterError) as exc:
        validate_profile({**OK, "endpoint": endpoint})
    assert exc.value.code == "profile_invalid"
    assert "auth_enc" in exc.value.message


@pytest.mark.parametrize("protocol, endpoint", [
    ("mqtt", "192.168.1.1:502"),
    ("http_json", "edge/gw-01/telemetry"),
])
def test_plain_endpoint_is_accepted(protocol, endpoint):
    p = validate_profile({**OK, "protocol": protocol, "endpoint": endpoint})
    assert p.endpoint == endpoint


def test_rtsp_requires_rtsp_scheme_and_hostname():
    with pytest.raises(AdapterError) as exc:
        validate_profile({**OK, "endpoint": "/var/lib/edgepilot/a.mp4"})
    assert exc.value.code == "profile_invalid"
    assert "rtsp://" in exc.value.message


def test_file_rejects_url_scheme():
    with pytest.raises(AdapterError) as exc:
        validate_profile({**OK, "protocol": "file", "endpoint": "rtsp://cam/main"})
    assert exc.value.code == "profile_invalid"
    assert "://" in exc.value.message


def test_file_accepts_absolute_path(tmp_path):
    path = str(tmp_path / "clip.mp4")
    p = validate_profile({**OK, "protocol": "file", "endpoint": path})
    assert p.endpoint == path


@pytest.mark.parametrize("value", ["abc", 0])
def test_timeout_params_must_be_positive_numbers(value):
    with pytest.raises(AdapterError) as exc:
        validate_profile({**OK, "params": {"probe_timeout_ms": value}})
    assert exc.value.code == "profile_invalid"
    assert "probe_timeout_ms" in exc.value.message
    assert "必须是正数" in exc.value.message


@pytest.mark.parametrize("key", ["password", "passwd", "pwd", "token", "secret"])
def test_credentials_in_params_are_rejected(key):
    with pytest.raises(AdapterError) as exc:
        validate_profile({**OK, "params": {key: "x"}})
    assert exc.value.code == "profile_invalid"
    assert exc.value.message == "params: 禁止内嵌凭据"


def test_malformed_url_is_rejected():
    with pytest.raises(AdapterError) as exc:
        validate_profile({**OK, "endpoint": "rtsp://[::1"})
    assert exc.value.code == "profile_invalid"
    assert "URL 格式非法" in exc.value.message


@pytest.mark.parametrize("mutate, needle", [
    ({"protocol": "carrier-pigeon"}, "protocol"),
    ({"endpoint": ""}, "endpoint"),
    ({"capabilities": ["video.unknown"]}, "video.unknown"),
    ({"points": [{"key": "a", "direction": "read"}, {"key": "a", "direction": "read"}]}, "重复"),
    ({"points": [{"key": "a", "scale": "abc"}]}, "points[0].scale"),
    ({"points": [{"key": "a", "enabled": "false"}]}, "points[0].enabled"),
    ({"points": [{"key": "a", "enabled": 0}]}, "points[0].enabled"),
])
def test_invalid_fields_are_located(mutate, needle):
    with pytest.raises(AdapterError) as exc:
        validate_profile({**OK, **mutate})
    assert needle in exc.value.message


def test_reserved_capability_is_accepted():
    # spec §5.2：video.ptz 仅词表保留，名字合法但无驱动实现，由能力路由返回 409。
    profile = validate_profile({**OK, "capabilities": ["device.health", "video.ptz"]})
    assert "video.ptz" in profile.capabilities
