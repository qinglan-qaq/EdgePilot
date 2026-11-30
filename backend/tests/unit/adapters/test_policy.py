import pytest

from app.adapters.base import AdapterError
from app.adapters.policy import ensure_target_allowed


def test_loopback_is_allowed_when_private_allowed():
    # allow_private=True 时 loopback 放行，即使白名单为空。
    ensure_target_allowed(
        "rtsp://127.0.0.1:554/main",
        protocol="rtsp", allowed_cidrs="", allow_private=True,
    )


def test_empty_cidrs_rejects_public_target_when_private_disallowed():
    with pytest.raises(AdapterError) as exc:
        ensure_target_allowed(
            "rtsp://10.1.2.3/main",
            protocol="rtsp", allowed_cidrs="", allow_private=False,
        )
    assert exc.value.code == "profile_invalid"
    assert "device_allowed_cidrs 为空即拒绝" in exc.value.message


def test_target_must_fall_inside_allowed_cidrs():
    ensure_target_allowed(
        "rtsp://10.1.2.3/main",
        protocol="rtsp", allowed_cidrs="10.0.0.0/8", allow_private=False,
    )
    with pytest.raises(AdapterError) as exc:
        ensure_target_allowed(
            "rtsp://192.168.1.1/main",
            protocol="rtsp", allowed_cidrs="10.0.0.0/8", allow_private=False,
        )
    assert exc.value.code == "profile_invalid"
    assert "目标地址不在允许网段" in exc.value.message


def test_file_absolute_path_skips_policy():
    # file 绝对路径没有 hostname，不做网络边界校验。
    ensure_target_allowed(
        "/var/lib/edgepilot/videos/a.mp4",
        protocol="file", allowed_cidrs="", allow_private=False,
    )


@pytest.mark.parametrize("endpoint", ["rtsp://192.168.1.10/main", "rtsp://127.0.0.1/main"])
def test_allow_private_accepts_rfc1918_and_loopback(endpoint):
    ensure_target_allowed(
        endpoint, protocol="rtsp", allowed_cidrs="", allow_private=True
    )


@pytest.mark.parametrize("endpoint", [
    "rtsp://169.254.169.254/latest/meta-data",
    "rtsp://[fe80::1]/main",
    "rtsp://0.0.0.0/main",
])
def test_allow_private_still_rejects_link_local_and_unspecified(endpoint):
    # 即使显式允许全网段，云元数据/链路本地/未指定地址也不能放行。
    with pytest.raises(AdapterError) as exc:
        ensure_target_allowed(
            endpoint,
            protocol="rtsp",
            allowed_cidrs="0.0.0.0/0,::/0",
            allow_private=True,
        )
    assert exc.value.code == "profile_invalid"


def test_scheme_less_host_port_is_enforced_for_modbus():
    ensure_target_allowed(
        "192.168.10.21:502",
        protocol="modbus_tcp", allowed_cidrs="192.168.0.0/16", allow_private=False,
    )
    with pytest.raises(AdapterError) as exc:
        ensure_target_allowed(
            "192.168.10.21:502",
            protocol="modbus_tcp", allowed_cidrs="10.0.0.0/8", allow_private=False,
        )
    assert exc.value.code == "profile_invalid"


def test_mqtt_skips_network_policy():
    # mqtt 是订阅而不是设备连接，不做目标网段校验。
    ensure_target_allowed(
        "192.168.10.21:1883",
        protocol="mqtt", allowed_cidrs="", allow_private=False,
    )
