"""密钥策略与 Fernet 密钥来源的单元测试。

大部分用例直接构造 ``Settings``，不依赖进程环境；只有 fail-fast 与
crypto 空 key 用例需要临时改环境变量，改动前后都清 ``Settings`` 缓存，
避免污染同一 pytest 进程里的后续用例。
"""

import pytest

from app.core.config import Settings, get_settings, validate_secret_settings

VALID_FERNET_KEY = "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="
# 公开示例值（docker/compose/.env.example）；非 test 启动必须被拒绝。
DEMO_FERNET_KEY = "IBY1pyFmYnlOPALuciV6j_e86a9dMpR3L4du8iyw6P8="


def test_default_jwt_secret_rejected_in_dev():
    s = Settings(
        env="dev",
        jwt_secret="dev-only-change-me",
        secret_encryption_key=VALID_FERNET_KEY,
    )
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        validate_secret_settings(s)


def test_empty_encryption_key_rejected_in_dev():
    s = Settings(
        env="dev",
        jwt_secret="a-strong-jwt-secret-for-tests-0123456789",
        secret_encryption_key="",
    )
    with pytest.raises(RuntimeError, match="SECRET_ENCRYPTION_KEY"):
        validate_secret_settings(s)


def test_invalid_fernet_key_rejected():
    bad_key = "not-a-valid-fernet-key-0123456789"
    s = Settings(
        env="dev",
        jwt_secret="a-strong-jwt-secret-for-tests-0123456789",
        secret_encryption_key=bad_key,
    )
    with pytest.raises(RuntimeError, match="SECRET_ENCRYPTION_KEY") as excinfo:
        validate_secret_settings(s)
    assert bad_key not in str(excinfo.value)


def test_test_env_is_exempt():
    s = Settings(env="test", jwt_secret="", secret_encryption_key="")
    validate_secret_settings(s)  # 不抛即通过


@pytest.mark.parametrize("placeholder", ["change-me-in-prod", "changeme", "replace-me"])
def test_forbidden_jwt_secret_placeholders_rejected(placeholder):
    s = Settings(
        env="dev",
        jwt_secret=placeholder,
        secret_encryption_key=VALID_FERNET_KEY,
    )
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        validate_secret_settings(s)


def test_demo_fernet_key_rejected():
    s = Settings(
        env="dev",
        jwt_secret="a-strong-jwt-secret-for-tests-0123456789",
        secret_encryption_key=DEMO_FERNET_KEY,
    )
    with pytest.raises(RuntimeError, match="SECRET_ENCRYPTION_KEY") as excinfo:
        validate_secret_settings(s)
    assert DEMO_FERNET_KEY not in str(excinfo.value)


def test_empty_jwt_secret_rejected_in_dev():
    s = Settings(
        env="dev",
        jwt_secret="",
        secret_encryption_key=VALID_FERNET_KEY,
    )
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        validate_secret_settings(s)


def test_strong_explicit_secrets_accepted_in_dev():
    s = Settings(
        env="dev",
        jwt_secret="a-strong-jwt-secret-for-tests-0123456789",
        secret_encryption_key=VALID_FERNET_KEY,
    )
    validate_secret_settings(s)  # 不抛即通过


@pytest.fixture
def empty_encryption_key(monkeypatch):
    """临时清空 SECRET_ENCRYPTION_KEY；进出都清缓存，防止污染后续用例。"""
    monkeypatch.setenv("SECRET_ENCRYPTION_KEY", "")
    get_settings.cache_clear()
    try:
        yield monkeypatch
    finally:
        get_settings.cache_clear()


def test_crypto_requires_explicit_key(empty_encryption_key):
    from app.core.crypto import decrypt_key, encrypt_key

    with pytest.raises(RuntimeError, match="SECRET_ENCRYPTION_KEY"):
        encrypt_key("x")

    empty_encryption_key.setenv("SECRET_ENCRYPTION_KEY", VALID_FERNET_KEY)
    get_settings.cache_clear()
    assert decrypt_key(encrypt_key("x")) == "x"


@pytest.fixture
def dev_env_for_fail_fast(monkeypatch):
    """把进程环境切成 dev + 默认/空密钥；teardown 先清缓存，再恢复环境。"""
    monkeypatch.setenv("ENV", "dev")
    monkeypatch.setenv("JWT_SECRET", "dev-only-change-me")
    monkeypatch.setenv("SECRET_ENCRYPTION_KEY", "")
    get_settings.cache_clear()
    try:
        yield
    finally:
        get_settings.cache_clear()


def test_create_app_fail_fast_is_isolated(dev_env_for_fail_fast):
    from app.main import create_app

    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        create_app()


def test_settings_cache_restored_after_fail_fast():
    """紧接 fail-fast 用例，证明缓存与环境已恢复为 test。"""
    assert get_settings().env == "test"


def test_worker_process_init_fail_fast_uses_system_exit(dev_env_for_fail_fast):
    """Celery 的 Signal.send 会吞掉普通 Exception，必须用 SystemExit 终止进程。"""
    from app.worker import worker_process_init

    with pytest.raises(SystemExit) as excinfo:
        worker_process_init.send(sender="test")
    assert excinfo.value.code == 1


def test_settings_cache_restored_after_worker_fail_fast():
    assert get_settings().env == "test"


def test_mqtt_enabled_requires_credentials_in_non_test_env():
    s = Settings(
        env="dev",
        jwt_secret="a-strong-jwt-secret-for-tests-0123456789",
        secret_encryption_key=VALID_FERNET_KEY,
        mqtt_enabled=True,
        mqtt_username="",
        mqtt_password="",
    )
    with pytest.raises(RuntimeError, match="MQTT_"):
        validate_secret_settings(s)

    ok = Settings(
        env="dev",
        jwt_secret="a-strong-jwt-secret-for-tests-0123456789",
        secret_encryption_key=VALID_FERNET_KEY,
        mqtt_enabled=True,
        mqtt_username="edgepilot",
        mqtt_password="strong-password",
    )
    validate_secret_settings(ok)
