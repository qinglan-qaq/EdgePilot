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
    pair = await _login(client)
    r = await client.post(
        "/api/v1/auth/logout",
        headers=auth_headers(pair["access_token"]),
        json={"refresh_token": pair["access_token"]},
    )
    assert r.status_code == 200

    # body 里放的是 access，类型不符应被忽略；access 仍由 creds 路径撤销。
    r2 = await client.get(
        "/api/v1/auth/me", headers=auth_headers(pair["access_token"])
    )
    assert r2.status_code == 401
