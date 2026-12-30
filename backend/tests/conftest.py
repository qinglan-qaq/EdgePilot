"""Shared pytest fixtures.

本文件提供数据库/会话/client/种子用户夹具以及认证相关夹具
（auth_headers / login_token / admin_token / viewer_token /
other_tenant_token）。

`migrated_db` 是 session 级 autouse：每次测试会话把测试库 upgrade 到 head。
所有 session 都绑到同一个连接 + 外层事务，测试结束整体回滚。
"""

import os

# 测试环境引导：必须在导入任何 ``app...`` 模块之前完成。
# ENV 强制覆盖为 test，测试绝不能继承外部 shell 的 dev/prod 标识。
# 下面两个密钥仅用于测试，禁止在任何非测试环境复用。
os.environ["ENV"] = "test"
os.environ["LLM_MODE"] = "mock"
os.environ["DEEPSEEK_API_KEY"] = ""
os.environ["RAG_SERVICE_URL"] = ""
os.environ.setdefault("JWT_SECRET", "test-jwt-secret-0123456789abcdef0123456789")
os.environ.setdefault(
    "SECRET_ENCRYPTION_KEY", "IBY1pyFmYnlOPALuciV6j_e86a9dMpR3L4du8iyw6P8="
)

import json
import uuid
from pathlib import Path

import pytest
import redis.asyncio as aioredis
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.core.security import hash_password
from app.db import get_db
from app.main import create_app
from app.models.user import User

PASSWORD = "Passw0rd!"
ADMIN_EMAIL = "admin@edgepilot.local"
VIEWER_EMAIL = "viewer@edgepilot.local"
OTHER_ADMIN_EMAIL = "other_tenant_admin@edgepilot.local"
TENANT = uuid.UUID(get_settings().tenant_default_id)
OTHER_TENANT = uuid.UUID("00000000-0000-0000-0000-000000000002")


@pytest.fixture(scope="session", autouse=True)
def migrated_db():
    """测试库建表一次。alembic/env.py 读 DATABASE_URL，所以临时指向 test 库。"""
    from alembic import command
    from alembic.config import Config

    old = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = get_settings().test_database_url
    try:
        command.upgrade(Config(str(Path(__file__).resolve().parents[1] / "alembic.ini")), "head")
    finally:
        if old is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = old


@pytest.fixture
async def db_conn(migrated_db):
    """所有 session 都绑到同一个连接 + 外层事务，测试结束整体回滚。"""
    engine = create_async_engine(get_settings().test_database_url, poolclass=NullPool)
    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            yield conn
        finally:
            await tx.rollback()
    await engine.dispose()


@pytest.fixture
async def session(db_conn):
    # create_savepoint：Session 的 commit/rollback 只收敛到 SAVEPOINT，不会把
    # 外层夹具事务整体提交或回滚。个别用例在 IntegrityError 后 rollback 时，
    # 夹具数据仍然保留，只有本次失败写入被撤销。
    async with async_sessionmaker(
        bind=db_conn,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )() as s:
        yield s


@pytest.fixture
async def session_factory(db_conn):
    return async_sessionmaker(
        bind=db_conn,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )


@pytest.fixture
async def client(session):
    app = create_app()

    async def _override_get_db():
        yield session

    app.dependency_overrides[get_db] = _override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture
async def seeded_users(session):
    """同一租户 admin/viewer + 另一租户 admin；只 flush，外层事务统一回滚。"""
    users = [
        User(tenant_id=TENANT, email=ADMIN_EMAIL, password_hash=hash_password(PASSWORD),
             display_name="Admin", role="admin", status="active"),
        User(tenant_id=TENANT, email=VIEWER_EMAIL, password_hash=hash_password(PASSWORD),
             display_name="Viewer", role="viewer", status="active"),
        User(tenant_id=OTHER_TENANT, email=OTHER_ADMIN_EMAIL,
             password_hash=hash_password(PASSWORD), display_name="Other", role="admin",
             status="active"),
    ]
    session.add_all(users)
    await session.flush()
    return users


def auth_headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def login_token(client, email: str, password: str = PASSWORD) -> str:
    r = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    return r.json()["data"]["access_token"]


@pytest.fixture
async def admin_token(client, seeded_users):
    return await login_token(client, ADMIN_EMAIL)


@pytest.fixture
async def viewer_token(client, seeded_users):
    return await login_token(client, VIEWER_EMAIL)


@pytest.fixture
async def other_tenant_token(client, seeded_users):
    return await login_token(client, OTHER_ADMIN_EMAIL)


@pytest.fixture
async def redis_client():
    client = aioredis.from_url(get_settings().redis_url, decode_responses=True)
    try:
        yield client
    finally:
        await client.aclose()


# ---------------------------------------------------------------- Task 12: LLM 夹具

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "llm"


@pytest.fixture(scope="session", autouse=True)
def disable_celery_enqueue():
    """测试绝不连接真实 broker；需要断言入队的用例自行 monkeypatch。"""
    settings = get_settings()
    previous = settings.celery_enabled
    settings.celery_enabled = False
    yield
    settings.celery_enabled = previous


@pytest.fixture(scope="session", autouse=True)
def llm_fixtures():
    """写入两个确定性 mock 响应，供 integration 测试使用。"""
    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
    (FIXTURE_DIR / "device_ok.json").write_text(json.dumps({
        "content": '{"answer": "设备在线", "evidence": [{"type": "metric", "ref": "m1"}]}',
        "finish_reason": "stop",
        "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
    }, ensure_ascii=False), encoding="utf-8")
    (FIXTURE_DIR / "device_bad.json").write_text(json.dumps({
        "content": '{"answer": 123}',       # 类型错且缺 evidence
        "finish_reason": "stop",
        "usage": {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16},
    }, ensure_ascii=False), encoding="utf-8")
    return FIXTURE_DIR


async def _make_published_agent(
    client,
    admin_token,
    name: str,
    mock_fixture: str,
    *,
    agent_type: str = "device",
    config_extra: dict | None = None,
) -> int:
    """创建并发布一个 Agent，返回 id。

    ``agent_type`` / ``config_extra`` 供 P3 领域契约测试覆盖其它角色；
    默认值与 Task 12 的设备夹具完全一致。
    """
    config = {"system_prompt": "你是设备诊断助手", "mock_fixture": mock_fixture}
    if config_extra:
        config.update(config_extra)
    payload = {"name": name, "agent_type": agent_type,
               "prompt_template_id": None, "prompt_version": None,
               "config": config}
    created = (await client.post("/api/v1/agents", json=payload,
                                 headers=auth_headers(admin_token))).json()["data"]
    await client.post(f"/api/v1/agents/{created['id']}/publish",
                      headers=auth_headers(admin_token))
    return created["id"]


@pytest.fixture
async def seeded_agent(client, admin_token, llm_fixtures):
    return await _make_published_agent(client, admin_token, "device-check", "device_ok")


@pytest.fixture
async def seeded_agent_bad_output(client, admin_token, llm_fixtures):
    return await _make_published_agent(client, admin_token, "device-bad", "device_bad")
