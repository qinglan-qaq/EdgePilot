"""模型配置服务与路由集成测试。

这些用例需要真实数据库：密钥加密、租户过滤与唯一约束都依赖 DB 行为，
因此放在 integration 下。所有 session 绑定外层事务，测试结束统一回滚。
"""

import json

import pytest
from sqlalchemy import select

from app.core.crypto import decrypt_key
from app.core.tenancy import reset_tenant_id, set_tenant_id
from app.models.model_config import ModelConfig
from app.schemas.model import ModelOut
from app.services.model_service import ModelService
from tests.conftest import TENANT, auth_headers

MODEL_PAYLOAD = {
    "name": "ds",
    "model_type": "llm",
    "provider": "deepseek",
    "model_name": "deepseek-chat",
}


@pytest.fixture(autouse=True)
def tenant_ctx():
    """服务层直接调用时没有请求依赖，需要显式建立租户上下文。"""
    token = set_tenant_id(TENANT)
    try:
        yield
    finally:
        reset_tenant_id(token)


async def _get_row(session, model_id: int) -> ModelConfig:
    row = await session.scalar(select(ModelConfig).where(ModelConfig.id == model_id))
    assert row is not None
    return row


async def test_api_key_is_encrypted_at_rest(session):
    svc = ModelService(session)
    created = await svc.create(tenant_id=TENANT, api_key="sk-plain", **MODEL_PAYLOAD)

    row = await _get_row(session, created.id)
    assert row.api_key_enc != "sk-plain"
    assert decrypt_key(row.api_key_enc) == "sk-plain"
    # 密文不能原样包含明文
    assert "sk-plain" not in row.api_key_enc


async def test_model_out_never_exposes_key(session):
    svc = ModelService(session)
    created = await svc.create(tenant_id=TENANT, api_key="sk-plain", **MODEL_PAYLOAD)

    row = await _get_row(session, created.id)
    dumped = ModelOut.model_validate(row).model_dump()

    assert "api_key" not in dumped
    assert "api_key_enc" not in dumped
    serialized = json.dumps(dumped, default=str)
    assert "sk-plain" not in serialized
    assert row.api_key_enc not in serialized


async def test_prices_default_to_null(session):
    svc = ModelService(session)
    created = await svc.create(tenant_id=TENANT, **MODEL_PAYLOAD)

    row = await _get_row(session, created.id)
    assert row.input_price_per_1k is None
    assert row.output_price_per_1k is None
    assert row.cached_price_per_1k is None

    dumped = ModelOut.model_validate(row).model_dump()
    assert dumped["input_price_per_1k"] is None
    assert dumped["output_price_per_1k"] is None
    assert dumped["cached_price_per_1k"] is None


async def test_connection_mock_returns_ok(session):
    svc = ModelService(session)
    created = await svc.create(
        tenant_id=TENANT,
        name="mock-model",
        model_type="llm",
        provider="mock",
        model_name="mock",
    )

    assert await svc.test_connection(created.id) == {"ok": True, "latency_ms": 0}


async def test_connection_without_api_key_is_not_ok(session):
    svc = ModelService(session)
    created = await svc.create(tenant_id=TENANT, **MODEL_PAYLOAD)

    result = await svc.test_connection(created.id)
    assert result["ok"] is False
    assert "error_code" in result


async def test_update_can_rotate_key(session):
    svc = ModelService(session)
    created = await svc.create(tenant_id=TENANT, api_key="sk-old", **MODEL_PAYLOAD)

    row = await _get_row(session, created.id)
    old_enc = row.api_key_enc
    assert decrypt_key(old_enc) == "sk-old"

    await svc.update(created.id, api_key="sk-new")
    row = await _get_row(session, created.id)
    assert row.api_key_enc != old_enc
    assert decrypt_key(row.api_key_enc) == "sk-new"

    rotated_enc = row.api_key_enc
    await svc.update(created.id, name="ds-renamed")
    row = await _get_row(session, created.id)
    assert row.name == "ds-renamed"
    # 未传 api_key 时密文保持不变
    assert row.api_key_enc == rotated_enc
    assert decrypt_key(row.api_key_enc) == "sk-new"


async def test_models_write_requires_admin(client, admin_token, viewer_token):
    payload = {**MODEL_PAYLOAD, "api_key": "sk-plain"}

    r = await client.post(
        "/api/v1/models", json=payload, headers=auth_headers(viewer_token)
    )
    assert r.status_code == 403
    assert r.json()["code"] == 403

    r = await client.post(
        "/api/v1/models", json=payload, headers=auth_headers(admin_token)
    )
    assert r.status_code == 200
    body = r.json()
    assert body["code"] == 0
    assert body["data"]["name"] == "ds"
    # 响应永不回显密钥
    assert "api_key" not in body["data"]
    assert "api_key_enc" not in body["data"]
    assert "sk-plain" not in r.text


async def test_models_read_allows_viewer(client, viewer_token):
    r = await client.get("/api/v1/models", headers=auth_headers(viewer_token))
    assert r.status_code == 200
    body = r.json()
    assert body["code"] == 0
    assert body["data"]["total"] == 0


async def test_resolve_llm_runtime_prefers_tenant_model_and_falls_back_to_settings(session):
    from app.agents.model_runtime import LLMRuntime, resolve_llm_runtime
    from app.core.config import get_settings

    settings = get_settings()
    # 无配置时回退 settings 默认 DeepSeek 参数
    fallback = await resolve_llm_runtime(session, tenant_id=TENANT)
    assert isinstance(fallback, LLMRuntime)
    assert fallback.provider == "deepseek"
    assert fallback.model_name == settings.llm_model
    assert fallback.base_url == settings.llm_base_url
    assert fallback.api_key == settings.deepseek_api_key
    assert fallback.model_config is None

    svc = ModelService(session)
    created = await svc.create(
        tenant_id=TENANT,
        name="deepseek-runtime",
        model_type="llm",
        provider="deepseek",
        model_name="deepseek-flash",
        base_url="https://api.deepseek.com",
        api_key="sk-runtime",
    )
    runtime = await resolve_llm_runtime(session, tenant_id=TENANT, model_config_id=created.id)
    assert runtime.provider == "deepseek"
    assert runtime.model_name == "deepseek-flash"
    assert runtime.base_url == "https://api.deepseek.com"
    assert runtime.api_key == "sk-runtime"
    assert runtime.model_config is not None
    assert runtime.model_config.id == created.id

    # 按 tenant_id 缺省取第一条 active llm 配置
    auto = await resolve_llm_runtime(session, tenant_id=TENANT)
    assert auto.model_config is not None
    assert auto.model_config.id == created.id

    with pytest.raises(ValueError, match="model_config_not_found"):
        await resolve_llm_runtime(session, tenant_id=TENANT, model_config_id=999999999)


async def test_update_clear_api_key_and_explicit_none_keeps_key(session):
    svc = ModelService(session)
    created = await svc.create(tenant_id=TENANT, api_key="sk-keep", **MODEL_PAYLOAD)

    # api_key=None 不是清除指令，必须保留原密文
    await svc.update(created.id, api_key=None)
    row = await _get_row(session, created.id)
    assert decrypt_key(row.api_key_enc) == "sk-keep"
    assert row.has_api_key is True

    await svc.update(created.id, clear_api_key=True)
    row = await _get_row(session, created.id)
    assert row.api_key_enc is None
    assert row.has_api_key is False


async def test_api_clear_api_key_and_rename_preserves_key(client, admin_token, session):
    r = await client.post(
        "/api/v1/models",
        json={**MODEL_PAYLOAD, "api_key": "sk-api-key"},
        headers=auth_headers(admin_token),
    )
    assert r.status_code == 200
    model_id = r.json()["data"]["id"]
    assert r.json()["data"]["has_api_key"] is True

    # 仅改名字：密钥保留
    r = await client.patch(
        f"/api/v1/models/{model_id}",
        json={"name": "ds-renamed"},
        headers=auth_headers(admin_token),
    )
    assert r.status_code == 200
    assert r.json()["data"]["has_api_key"] is True
    row = await _get_row(session, model_id)
    assert decrypt_key(row.api_key_enc) == "sk-api-key"

    # 显式 clear_api_key=true：清除密钥
    r = await client.patch(
        f"/api/v1/models/{model_id}",
        json={"clear_api_key": True},
        headers=auth_headers(admin_token),
    )
    assert r.status_code == 200
    assert r.json()["data"]["has_api_key"] is False
    row = await _get_row(session, model_id)
    assert row.api_key_enc is None


async def test_model_type_and_provider_are_validated(client, admin_token, session):
    bad_type = await client.post(
        "/api/v1/models",
        json={**MODEL_PAYLOAD, "model_type": "vision"},
        headers=auth_headers(admin_token),
    )
    assert bad_type.status_code == 422

    bad_provider = await client.post(
        "/api/v1/models",
        json={**MODEL_PAYLOAD, "provider": "anthropic"},
        headers=auth_headers(admin_token),
    )
    assert bad_provider.status_code == 422

    r = await client.post(
        "/api/v1/models",
        json={**MODEL_PAYLOAD, "model_type": "embedding", "provider": "local"},
        headers=auth_headers(admin_token),
    )
    assert r.status_code == 200
    model_id = r.json()["data"]["id"]

    bad_patch = await client.patch(
        f"/api/v1/models/{model_id}",
        json={"provider": "unknown"},
        headers=auth_headers(admin_token),
    )
    assert bad_patch.status_code == 422


async def test_model_crud_writes_audit_never_with_secret(client, admin_token, session):
    from app.models.audit import AuditLog

    r = await client.post(
        "/api/v1/models",
        json={
            "name": "mock-audit",
            "model_type": "llm",
            "provider": "mock",
            "model_name": "mock",
            "api_key": "sk-audit-secret",
        },
        headers=auth_headers(admin_token),
    )
    assert r.status_code == 200
    model_id = r.json()["data"]["id"]
    row = await _get_row(session, model_id)
    ciphertext = row.api_key_enc

    r = await client.patch(
        f"/api/v1/models/{model_id}",
        json={"name": "mock-audit-2", "api_key": "sk-audit-rotated"},
        headers=auth_headers(admin_token),
    )
    assert r.status_code == 200

    r = await client.post(
        f"/api/v1/models/{model_id}/test", headers=auth_headers(admin_token)
    )
    assert r.status_code == 200
    assert r.json()["data"]["ok"] is True

    r = await client.delete(
        f"/api/v1/models/{model_id}", headers=auth_headers(admin_token)
    )
    assert r.status_code == 200

    rows = (
        await session.scalars(
            select(AuditLog)
            .where(AuditLog.action.like("model.%"))
            .order_by(AuditLog.id)
        )
    ).all()
    by_action = {row.action: row for row in rows}
    assert {"model.create", "model.update", "model.test", "model.delete"} <= set(by_action)

    for action in ("model.create", "model.update", "model.test", "model.delete"):
        audit = by_action[action]
        assert audit.resource_type == "model"
        assert audit.resource_id == model_id
        assert audit.detail is not None
        assert audit.detail["name"]
        assert audit.user_id is not None

    assert by_action["model.create"].detail["name"] == "mock-audit"
    assert by_action["model.update"].detail["name"] == "mock-audit-2"
    assert by_action["model.test"].detail["ok"] is True
    assert by_action["model.delete"].detail["name"] == "mock-audit-2"

    serialized = json.dumps([row.detail for row in rows], default=str)
    assert "sk-audit-secret" not in serialized
    assert "sk-audit-rotated" not in serialized
    assert ciphertext not in serialized
