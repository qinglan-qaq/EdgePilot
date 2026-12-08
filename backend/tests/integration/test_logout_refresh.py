"""登出吊销 refresh token 的集成测试。

旧客户端不传 body 时保持原有行为（只撤销 access）；Redis 不可用则按
现有 ``test_auth_flow.py`` 的方式 skip，CI 有 Redis 必须真实执行。
"""

import pytest
import redis.asyncio as aioredis

from app.core.config import get_settings
from tests.conftest import ADMIN_EMAIL, PASSWORD, auth_headers


async def _redis_available() -> bool:
    client = aioredis.from_url(
        get_settings().redis_url, socket_connect_timeout=0.5, socket_timeout=0.5
    )
    try:
        return bool(await client.ping())
    except Exception:
        return False
    finally:
        await client.aclose()


@pytest.fixture
async def redis_ready():
    if not await _redis_available():
        pytest.skip("Redis 不可达，跳过令牌 denylist 测试")


async def _login(client) -> dict:
    r = await client.post(
        "/api/v1/auth/login", json={"email": ADMIN_EMAIL, "password": PASSWORD}
    )
    assert r.status_code == 200
    return r.json()["data"]


async def test_logout_denies_refresh_token(client, seeded_users, redis_ready):
    pair = await _login(client)
    r = await client.post(
        "/api/v1/auth/logout",
        headers=auth_headers(pair["access_token"]),
        json={"refresh_token": pair["refresh_token"]},
    )
    assert r.status_code == 200

    r2 = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": pair["refresh_token"]}
    )
    assert r2.status_code == 401


async def test_logout_without_body_still_revokes_access(client, seeded_users, redis_ready):
    pair = await _login(client)
    r = await client.post(
        "/api/v1/auth/logout", headers=auth_headers(pair["access_token"])
    )
    assert r.status_code == 200

    r2 = await client.get(
        "/api/v1/auth/me", headers=auth_headers(pair["access_token"])
    )
    assert r2.status_code == 401


async def test_logout_ignores_wrong_token_type(client, seeded_users, redis_ready):
    session_a = await _login(client)
    session_b = await _login(client)
    access_a = session_a["access_token"]
    access_b = session_b["access_token"]

    # header 用 A，body 放 B（也是 access）：B 类型不符应被忽略，不得误撤销。
    r = await client.post(
        "/api/v1/auth/logout",
        headers=auth_headers(access_a),
        json={"refresh_token": access_b},
    )
    assert r.status_code == 200

    r2 = await client.get("/api/v1/auth/me", headers=auth_headers(access_a))
    assert r2.status_code == 401
    r3 = await client.get("/api/v1/auth/me", headers=auth_headers(access_b))
    assert r3.status_code == 200


async def test_deny_token_clamps_ttl_to_configured_caps(monkeypatch):
    """构造 exp 超过上限的令牌，证明 deny TTL 被 min(ttl, cap) 截断。

    不能用新签发令牌：其自然 TTL 本就 <= cap，删掉 clamp 也会通过。
    """
    from datetime import datetime, timedelta, timezone
    from unittest.mock import AsyncMock

    from app.core.config import get_settings
    from app.core.security import encode_payload
    from app.schemas.auth import TokenPayload
    from app.services import auth_service as auth_service_module
    from app.services.auth_service import AuthService

    settings = get_settings()
    access_cap = settings.access_token_minutes * 60
    refresh_cap = settings.refresh_token_days * 86400
    now = datetime.now(timezone.utc)
    common = {"sub": "1", "tid": str(settings.tenant_default_id), "role": "admin"}
    access_token = encode_payload(
        TokenPayload(
            **common,
            typ="access",
            iat=now,
            exp=now + timedelta(seconds=2 * access_cap),
            jti="access-over-cap",
        )
    )
    refresh_token = encode_payload(
        TokenPayload(
            **common,
            typ="refresh",
            iat=now,
            exp=now + timedelta(seconds=2 * refresh_cap),
            jti="refresh-over-cap",
        )
    )

    deny = AsyncMock()
    monkeypatch.setattr(auth_service_module, "deny", deny)

    await AuthService._deny_token(
        access_token, expected_typ="access", max_ttl_seconds=access_cap
    )
    await AuthService._deny_token(
        refresh_token, expected_typ="refresh", max_ttl_seconds=refresh_cap
    )

    assert deny.await_args_list[0].args == ("access-over-cap", access_cap)
    assert deny.await_args_list[1].args == ("refresh-over-cap", refresh_cap)


async def test_logout_with_expired_refresh_body_still_revokes_access(
    client, seeded_users, redis_ready
):
    """body 里是非法/过期 refresh：登出仍 200，access 仍被撤销。"""
    from datetime import datetime, timedelta, timezone

    from app.core.config import get_settings
    from app.core.security import encode_payload
    from app.schemas.auth import TokenPayload

    pair = await _login(client)
    now = datetime.now(timezone.utc)
    expired_refresh = encode_payload(
        TokenPayload(
            sub="1",
            tid=str(get_settings().tenant_default_id),
            role="admin",
            typ="refresh",
            iat=now - timedelta(days=30),
            exp=now - timedelta(days=29),
            jti="expired-refresh",
        )
    )

    r = await client.post(
        "/api/v1/auth/logout",
        headers=auth_headers(pair["access_token"]),
        json={"refresh_token": expired_refresh},
    )
    assert r.status_code == 200

    r2 = await client.get(
        "/api/v1/auth/me", headers=auth_headers(pair["access_token"])
    )
    assert r2.status_code == 401
