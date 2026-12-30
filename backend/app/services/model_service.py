"""模型配置业务逻辑。

所有查询都按 ``get_tenant_id()`` 过滤；``create`` 由调用方显式传入
``tenant_id``。密钥只在写入时用 Fernet 加密落库，读出路径不返回明文。
"""

import time
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.llm import LLMClient
from app.core.crypto import decrypt_key, encrypt_key
from app.core.exceptions import Conflict, NotFound
from app.core.tenancy import get_tenant_id
from app.models.agent import Agent
from app.models.model_config import ModelConfig
from app.services.audit_service import AuditService

# PATCH 允许更新的字段；api_key 单独处理，绝不直接赋值。
_UPDATABLE_FIELDS = frozenset(
    {
        "name",
        "model_type",
        "provider",
        "model_name",
        "base_url",
        "deployment_location",
        "params",
        "input_price_per_1k",
        "output_price_per_1k",
        "cached_price_per_1k",
    }
)


class ModelService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create(
        self,
        tenant_id: uuid.UUID,
        *,
        name: str,
        model_type: str,
        provider: str,
        model_name: str,
        base_url: str | None = None,
        deployment_location: str | None = None,
        params: dict | None = None,
        api_key: str | None = None,
        input_price_per_1k: Decimal | None = None,
        output_price_per_1k: Decimal | None = None,
        cached_price_per_1k: Decimal | None = None,
        user=None,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> ModelConfig:
        row = ModelConfig(
            tenant_id=tenant_id,
            name=name,
            model_type=model_type,
            provider=provider,
            model_name=model_name,
            base_url=base_url,
            deployment_location=deployment_location,
            params=params or {},
            api_key_enc=encrypt_key(api_key) if api_key else None,
            input_price_per_1k=input_price_per_1k,
            output_price_per_1k=output_price_per_1k,
            cached_price_per_1k=cached_price_per_1k,
        )
        self.session.add(row)
        try:
            await self.session.commit()
        except IntegrityError:
            await self.session.rollback()
            raise Conflict("模型名称已存在") from None
        # 取回 server_default（status / created_at 等）并保持对象可用。
        await self.session.refresh(row)
        await AuditService.write(
            self.session,
            action="model.create",
            resource_type="model",
            resource_id=row.id,
            detail={
                "name": row.name,
                "model_type": row.model_type,
                "provider": row.provider,
                "has_api_key": row.has_api_key,
            },
            user=user,
            ip=ip,
            user_agent=user_agent,
        )
        return row

    async def update(
        self,
        model_id: int,
        *,
        user=None,
        ip: str | None = None,
        user_agent: str | None = None,
        **fields: Any,
    ) -> ModelConfig:
        row = await self.get(model_id)

        # api_key=None 保持原密文；clear_api_key=True 显式清除；同时传入时以 api_key 为准。
        clear_api_key = bool(fields.pop("clear_api_key", False))
        api_key = fields.pop("api_key", None)
        api_key_changed = False
        if api_key is not None:
            row.api_key_enc = encrypt_key(api_key)
            api_key_changed = True
        elif clear_api_key:
            row.api_key_enc = None
            api_key_changed = True

        changed: list[str] = []
        for key, value in fields.items():
            if key not in _UPDATABLE_FIELDS:
                raise ValueError(f"不支持更新字段: {key}")
            setattr(row, key, value)
            changed.append(key)

        try:
            await self.session.commit()
        except IntegrityError:
            await self.session.rollback()
            raise Conflict("模型名称已存在") from None
        await self.session.refresh(row)
        detail: dict[str, Any] = {
            "name": row.name,
            "changed": sorted(changed),
            "has_api_key": row.has_api_key,
        }
        if api_key_changed:
            detail["api_key_changed"] = True
        await AuditService.write(
            self.session,
            action="model.update",
            resource_type="model",
            resource_id=row.id,
            detail=detail,
            user=user,
            ip=ip,
            user_agent=user_agent,
        )
        return row

    async def get(self, model_id: int) -> ModelConfig:
        row = await self.session.scalar(
            select(ModelConfig).where(
                ModelConfig.id == model_id,
                ModelConfig.tenant_id == get_tenant_id(),
            )
        )
        if row is None:
            raise NotFound("模型不存在")
        return row

    async def list(self, page: int = 1, page_size: int = 20) -> tuple[list[ModelConfig], int]:
        tenant_id = get_tenant_id()
        total = (
            await self.session.scalar(
                select(func.count())
                .select_from(ModelConfig)
                .where(ModelConfig.tenant_id == tenant_id)
            )
            or 0
        )
        rows = (
            await self.session.scalars(
                select(ModelConfig)
                .where(ModelConfig.tenant_id == tenant_id)
                .order_by(ModelConfig.id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).all()
        return list(rows), total

    async def delete(
        self,
        model_id: int,
        *,
        user=None,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> None:
        row = await self.get(model_id)
        referenced = await self.session.scalar(
            select(Agent.id)
            .where(
                Agent.tenant_id == get_tenant_id(),
                Agent.model_config_id == model_id,
            )
            .limit(1)
        )
        if referenced is not None:
            raise Conflict("模型被 Agent 引用")
        deleted_name = row.name
        await self.session.delete(row)
        await self.session.commit()
        await AuditService.write(
            self.session,
            action="model.delete",
            resource_type="model",
            resource_id=model_id,
            detail={"name": deleted_name},
            user=user,
            ip=ip,
            user_agent=user_agent,
        )

    async def test_connection(
        self,
        model_id: int,
        *,
        user=None,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> dict:
        """连通性测试：mock 直接成功，其余发起真实最小调用并据实返回。"""
        row = await self.get(model_id)
        result = await self._run_connection_test(row)
        detail: dict[str, Any] = {
            "name": row.name,
            "ok": result["ok"],
            "latency_ms": result.get("latency_ms"),
        }
        if result.get("error_code") is not None:
            detail["error_code"] = result["error_code"]
        if result.get("model") is not None:
            detail["model"] = result["model"]
        await AuditService.write(
            self.session,
            action="model.test",
            resource_type="model",
            resource_id=row.id,
            detail=detail,
            user=user,
            ip=ip,
            user_agent=user_agent,
        )
        return result

    async def _run_connection_test(self, row: ModelConfig) -> dict:
        if row.provider == "mock":
            return {"ok": True, "latency_ms": 0}
        if not row.api_key_enc:
            return {"ok": False, "latency_ms": 0, "error_code": "api_key_missing"}

        started = time.perf_counter()
        try:
            key = decrypt_key(row.api_key_enc)
        except Exception:  # noqa: BLE001 - 不泄露密文，按密钥无效处理
            return {
                "ok": False,
                "latency_ms": int((time.perf_counter() - started) * 1000),
                "error_code": "api_key_invalid",
            }

        llm = LLMClient(
            mode="real",
            api_key=key,
            base_url=row.base_url,
            model_config=row,
        )
        resp = await llm.chat(
            [{"role": "user", "content": "请只回复 OK"}],
            temperature=0.0,
        )
        latency_ms = int((time.perf_counter() - started) * 1000)
        if resp.error_code:
            return {
                "ok": False,
                "latency_ms": latency_ms,
                "error_code": resp.error_code,
            }
        return {"ok": True, "latency_ms": latency_ms, "model": resp.model_name}
