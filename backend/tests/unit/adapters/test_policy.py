import pytest

from app.adapters.base import AdapterError
from app.adapters.policy import ensure_target_allowed


def test_loopback_is_allowed_when_private_allowed():
    # allow_private=True 时 loopback 放行，即使白名单为空。
    ensure_target_allowed(
        "rtsp://127.0.0.1:554/main", allowed_cidrs="", allow_private=True
    )


def test_empty_cidrs_rejects_public_target_when_private_disallowed():
    with pytest.raises(AdapterError) as exc:
        ensure_target_allowed(
            "rtsp://10.1.2.3/main", allowed_cidrs="", allow_private=False
        )
    assert exc.value.code == "profile_invalid"
    assert "device_allowed_cidrs 为空即拒绝" in exc.value.message


def test_target_must_fall_inside_allowed_cidrs():
    ensure_target_allowed(
        "rtsp://10.1.2.3/main", allowed_cidrs="10.0.0.0/8", allow_private=False
    )
    with pytest.raises(AdapterError) as exc:
        ensure_target_allowed(
            "rtsp://192.168.1.1/main", allowed_cidrs="10.0.0.0/8", allow_private=False
        )
    assert exc.value.code == "profile_invalid"
    assert "目标地址不在允许网段" in exc.value.message


def test_file_absolute_path_skips_policy():
    # file 绝对路径没有 hostname，不做网络边界校验。
    ensure_target_allowed(
        "/var/lib/edgepilot/videos/a.mp4", allowed_cidrs="", allow_private=False
    )
