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
    assert p.timeout_ms("probe") == 5000


def test_missing_schema_version_is_rejected():
    with pytest.raises(AdapterError) as exc:
        validate_profile({k: v for k, v in OK.items() if k != "schema_version"})
    assert exc.value.code == "profile_invalid"
    assert "schema_version" in exc.value.message


def test_credentials_in_endpoint_are_rejected():
    with pytest.raises(AdapterError) as exc:
        validate_profile({**OK, "endpoint": "rtsp://user:pass@10.0.0.2/main"})
    assert "auth_enc" in exc.value.message


@pytest.mark.parametrize("mutate, needle", [
    ({"protocol": "carrier-pigeon"}, "protocol"),
    ({"endpoint": ""}, "endpoint"),
    ({"capabilities": ["video.unknown"]}, "video.unknown"),
    ({"points": [{"key": "a", "direction": "read"}, {"key": "a", "direction": "read"}]}, "重复"),
])
def test_invalid_fields_are_located(mutate, needle):
    with pytest.raises(AdapterError) as exc:
        validate_profile({**OK, **mutate})
    assert needle in exc.value.message


def test_reserved_capability_is_accepted():
    # spec §5.2：video.ptz 仅词表保留，名字合法但无驱动实现，由能力路由返回 409。
    profile = validate_profile({**OK, "capabilities": ["device.health", "video.ptz"]})
    assert "video.ptz" in profile.capabilities
