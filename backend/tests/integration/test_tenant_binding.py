"""租户纵深校验：access token 的 ``tid`` 必须与用户实际租户一致。"""

from app.core.security import create_token, decode_token
from tests.conftest import OTHER_TENANT, auth_headers


async def test_token_tid_mismatch_is_rejected(client, admin_token):
    payload = decode_token(admin_token)
    token = create_token(payload["sub"], str(OTHER_TENANT), payload["role"], "access")
    r = await client.get("/api/v1/auth/me", headers=auth_headers(token))
    assert r.status_code == 401


async def test_matching_tid_still_works(client, admin_token):
    r = await client.get("/api/v1/auth/me", headers=auth_headers(admin_token))
    assert r.status_code == 200
