"""知识库 embedding 补建脚本。

从 ``backend`` 目录运行::

    F:/Anaconda_env/edgepilot/python.exe scripts/reindex_knowledge.py --dry-run
    F:/Anaconda_env/edgepilot/python.exe scripts/reindex_knowledge.py --execute

- 默认只补建 ``embedding IS NULL`` 的历史分块；``--all`` 重嵌入全部；
- 未配置 embedding provider（``RAG_SERVICE_URL``）时直接退出且不写库；
- ``--dry-run`` 只打印将处理的统计，不调用 provider、不提交事务。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from pathlib import Path

# 允许 `python scripts/reindex_knowledge.py` 直接运行
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import get_settings  # noqa: E402
from app.db import get_session_factory  # noqa: E402
from app.rag.embedding import get_embedding_provider  # noqa: E402
from app.rag.reindex import DEFAULT_BATCH_SIZE, reindex_knowledge_chunks  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="为已有知识分块补建 embedding（默认只处理缺失 embedding 的分块）"
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="只统计，不调用 provider、不写库")
    mode.add_argument("--execute", action="store_true", help="实际调用 provider 并提交更新")
    parser.add_argument(
        "--all",
        action="store_true",
        help="重嵌入全部已有分块（含已有 embedding 的分块），默认只补缺失",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help=f"每次 embedding 请求的分块数（默认 {DEFAULT_BATCH_SIZE}）",
    )
    return parser


async def _run(args: argparse.Namespace) -> int:
    provider = get_embedding_provider()
    if not bool(getattr(provider, "available", False)):
        print(
            "embedding provider 不可用：请先配置 RAG_SERVICE_URL 后重试；未写入任何数据。",
            file=sys.stderr,
        )
        return 2

    settings = get_settings()
    tenant_id = uuid.UUID(settings.tenant_default_id)
    async with get_session_factory()() as session:
        summary = await reindex_knowledge_chunks(
            session,
            tenant_id=tenant_id,
            embedder=provider,
            dry_run=bool(args.dry_run),
            only_missing=not bool(args.all),
            batch_size=int(args.batch_size),
        )
    print(json.dumps(summary, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
