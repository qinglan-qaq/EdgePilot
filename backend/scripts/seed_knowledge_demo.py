"""P0-G 受控演示语料入库脚本。

从 ``backend`` 目录运行：:

    F:/Anaconda_env/edgepilot/python.exe scripts/seed_knowledge_demo.py

只选取 ``demo_manuals.DEMO_MANUALS`` 中的 8 篇中文手册，直接调用
``RagService(session).ingest_text(...)`` 写入 ``tenant_default_id`` 对应租户，
不经过外部 HTTP。幂等：重复执行返回 duplicate/created=false 视为成功。
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from pathlib import Path

# 允许 `python scripts/seed_knowledge_demo.py` 直接运行
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import get_settings  # noqa: E402
from app.core.tenancy import reset_tenant_id, set_tenant_id  # noqa: E402
from app.db import get_engine, get_session_factory  # noqa: E402
from app.rag.service import RagService  # noqa: E402
from scripts.demo_manuals import DEMO_MANUAL_FILENAMES, DEMO_MANUALS  # noqa: E402


async def seed_knowledge_demo() -> list[dict]:
    settings = get_settings()
    tenant_id = uuid.UUID(settings.tenant_default_id)
    token = set_tenant_id(tenant_id)
    found = {filename for filename, _, _ in DEMO_MANUALS}
    missing = [name for name in DEMO_MANUAL_FILENAMES if name not in found]
    if missing:
        raise RuntimeError(f"demo_manuals.MANUALS 缺少演示文档: {missing}")

    results: list[dict] = []
    try:
        async with get_session_factory()() as session:
            service = RagService(session)
            for filename, title, text in DEMO_MANUALS:
                result = await service.ingest_text(
                    tenant_id=tenant_id,
                    filename=filename,
                    text=text,
                    title=title,
                )
                results.append(result.to_dict())
    finally:
        reset_tenant_id(token)
        await get_engine().dispose()
    return results


def main() -> int:
    results = asyncio.run(seed_knowledge_demo())
    total_chunks = 0
    for item in results:
        total_chunks += item["chunk_count"]
        status = "created" if item["created"] else "duplicate"
        print(f"{status}: {item['title']}（{item['chunk_count']} 分块）")
    print(f"已入库文档 {len(results)} 篇，合计 {total_chunks} 分块")
    return 0


if __name__ == "__main__":
    sys.exit(main())
