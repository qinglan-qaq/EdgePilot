"""LLM 运行时解析：按租户模型配置优先，缺省回退平台 settings。"""

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.crypto import decrypt_key
from app.models.model_config import ModelConfig


@dataclass(frozen=True)
class LLMRuntime:
    provider: str
    model_name: str
    base_url: str | None
    api_key: str
    model_config: Any | None


async def resolve_llm_runtime(
    session: AsyncSession,
    *,
    tenant_id,
    model_config_id: int | None = None,
) -> LLMRuntime:
    settings = get_settings()
    row = None
    if model_config_id is not None:
        row = await session.scalar(
            select(ModelConfig).where(
                ModelConfig.tenant_id == tenant_id,
                ModelConfig.id == model_config_id,
                ModelConfig.model_type == "llm",
            )
        )
        if row is None:
            raise ValueError("model_config_not_found")
    else:
        row = await session.scalar(
            select(ModelConfig)
            .where(
                ModelConfig.tenant_id == tenant_id,
                ModelConfig.model_type == "llm",
                ModelConfig.status == "active",
            )
            .order_by(ModelConfig.id)
            .limit(1)
        )
    if row is not None:
        key = decrypt_key(row.api_key_enc) if row.api_key_enc else ""
        return LLMRuntime(
            provider=row.provider,
            model_name=row.model_name,
            base_url=row.base_url,
            api_key=key,
            model_config=row,
        )
    return LLMRuntime(
        provider="deepseek",
        model_name=settings.llm_model,
        base_url=settings.llm_base_url,
        api_key=settings.deepseek_api_key,
        model_config=None,
    )
