"""知识库 embedding 补建（reindex）集成测试。

覆盖：
- dry-run 只统计不写库；
- execute 回填 embedding 与 metadata 并保留原有 metadata；
- only_missing 重复执行跳过已有 embedding，--all 语义重嵌入；
- provider 不可用时拒绝执行且不写库；
- CLI 无 provider 时非零退出并给出清晰提示。
"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from app.models.knowledge import KnowledgeChunk
from app.rag.embedding import NullEmbeddingProvider
from app.rag.reindex import reindex_knowledge_chunks
from app.rag.service import RagService
from tests.conftest import OTHER_TENANT, TENANT

DOC = (
    "# 消防通道管理规范\n\n"
    + "消防通道不得堆放杂物，巡检人员需要检查疏散指示和应急照明。" * 30
    + "\n"
)


class FakeEmbedder:
    available = True
    model_name = "test-embedder"
    dimension = 1024

    def __init__(self, vector: list[float] | None = None):
        self.vector = vector or ([1.0] + [0.0] * 1023)
        self.calls: list[list[str]] = []

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        return [list(self.vector) for _ in texts]


async def _chunks_for(session, doc_id: str, tenant_id=TENANT):
    return (
        await session.scalars(
            select(KnowledgeChunk)
            .where(
                KnowledgeChunk.tenant_id == tenant_id,
                KnowledgeChunk.doc_id == doc_id,
            )
            .order_by(KnowledgeChunk.chunk_no)
        )
    ).all()


async def _seed_null_doc(session, *, tenant_id=TENANT, filename="fire.md") -> str:
    result = await RagService(session).ingest_text(
        tenant_id=tenant_id, filename=filename, text=DOC, title="消防通道管理规范", commit=False
    )
    await session.flush()
    assert result.embedding_available is False
    return result.doc_id


async def test_dry_run_reports_without_writing_then_execute_backfills(session):
    doc_id = await _seed_null_doc(session)
    chunks = await _chunks_for(session, doc_id)
    assert chunks and all(chunk.embedding is None for chunk in chunks)
    original_meta = [dict(chunk.meta or {}) for chunk in chunks]
    assert all(meta.get("embedding_available") is False for meta in original_meta)

    embedder = FakeEmbedder()
    preview = await reindex_knowledge_chunks(
        session, tenant_id=TENANT, embedder=embedder, dry_run=True
    )
    assert preview["dry_run"] is True
    assert preview["total"] == len(chunks)
    assert preview["missing"] == len(chunks)
    assert preview["updated"] == len(chunks)
    assert preview["skipped"] == 0
    assert preview["embedding_model"] == "test-embedder"
    assert embedder.calls == []

    session.expire_all()
    still_null = await _chunks_for(session, doc_id)
    assert all(chunk.embedding is None for chunk in still_null)
    assert all((chunk.meta or {}).get("embedding_available") is False for chunk in still_null)

    applied = await reindex_knowledge_chunks(
        session, tenant_id=TENANT, embedder=embedder, dry_run=False
    )
    assert applied["dry_run"] is False
    assert applied["total"] == len(chunks)
    assert applied["missing"] == len(chunks)
    assert applied["updated"] == len(chunks)
    assert applied["skipped"] == 0
    assert applied["embedding_model"] == "test-embedder"
    assert embedder.calls == [[chunk.content for chunk in chunks]]

    session.expire_all()
    filled = await _chunks_for(session, doc_id)
    for chunk, before in zip(filled, original_meta):
        assert chunk.embedding is not None
        assert len(chunk.embedding) == 1024
        assert chunk.embedding[0] == pytest.approx(1.0, abs=1e-6)
        assert chunk.meta["embedding_available"] is True
        assert chunk.meta["embedding_model"] == "test-embedder"
        assert chunk.meta["embedding_dimension"] == 1024
        # 原有 chunk 元数据保留
        assert chunk.meta["heading"] == before["heading"]
        assert chunk.meta["chunk_start"] == before["chunk_start"]


async def test_repeat_only_missing_skips_and_all_reembeds(session):
    doc_id = await _seed_null_doc(session)
    chunks = await _chunks_for(session, doc_id)

    embedder = FakeEmbedder()
    first = await reindex_knowledge_chunks(
        session, tenant_id=TENANT, embedder=embedder, dry_run=False
    )
    assert first["updated"] == len(chunks)
    calls_after_first = len(embedder.calls)

    repeat = await reindex_knowledge_chunks(
        session, tenant_id=TENANT, embedder=embedder, dry_run=False, only_missing=True
    )
    assert repeat["total"] == len(chunks)
    assert repeat["missing"] == 0
    assert repeat["updated"] == 0
    assert repeat["skipped"] == len(chunks)
    assert len(embedder.calls) == calls_after_first

    reembed = await reindex_knowledge_chunks(
        session, tenant_id=TENANT, embedder=embedder, dry_run=False, only_missing=False
    )
    assert reembed["total"] == len(chunks)
    assert reembed["missing"] == 0
    assert reembed["updated"] == len(chunks)
    assert reembed["skipped"] == 0
    assert len(embedder.calls) == calls_after_first + 1


async def test_batches_and_tenant_isolation(session):
    doc_id = await _seed_null_doc(session)
    other_doc = await _seed_null_doc(session, tenant_id=OTHER_TENANT, filename="other.md")
    session.expire_all()
    other_before = await _chunks_for(session, other_doc, tenant_id=OTHER_TENANT)
    assert other_before and all(chunk.embedding is None for chunk in other_before)

    embedder = FakeEmbedder()
    result = await reindex_knowledge_chunks(
        session, tenant_id=TENANT, embedder=embedder, dry_run=False, batch_size=1
    )
    assert result["updated"] == len(await _chunks_for(session, doc_id))
    assert len(embedder.calls) == result["updated"]
    assert all(len(batch) == 1 for batch in embedder.calls)

    session.expire_all()
    other_after = await _chunks_for(session, other_doc, tenant_id=OTHER_TENANT)
    assert all(chunk.embedding is None for chunk in other_after)


async def test_unavailable_provider_refuses_and_writes_nothing(session):
    doc_id = await _seed_null_doc(session)
    chunks = await _chunks_for(session, doc_id)

    with pytest.raises(RuntimeError, match="embedding"):
        await reindex_knowledge_chunks(
            session, tenant_id=TENANT, embedder=NullEmbeddingProvider(), dry_run=False
        )

    session.expire_all()
    after = await _chunks_for(session, doc_id)
    assert len(after) == len(chunks)
    assert all(chunk.embedding is None for chunk in after)


def test_cli_refuses_without_provider_returns_nonzero(monkeypatch, capsys):
    from scripts import reindex_knowledge

    monkeypatch.setattr(reindex_knowledge, "get_embedding_provider", lambda: NullEmbeddingProvider())
    called = []

    def _fail_factory():
        called.append(True)
        raise AssertionError("unavailable provider must not open a DB session")

    monkeypatch.setattr(reindex_knowledge, "get_session_factory", _fail_factory)
    code = reindex_knowledge.main(["--execute"])
    assert code != 0
    assert called == []
    output = capsys.readouterr()
    assert "embedding" in (output.out + output.err).lower()


async def test_cli_execute_path_backfills(session, session_factory, monkeypatch, capsys):
    from scripts import reindex_knowledge

    doc_id = await _seed_null_doc(session)
    embedder = FakeEmbedder()
    monkeypatch.setattr(reindex_knowledge, "get_embedding_provider", lambda: embedder)
    monkeypatch.setattr(reindex_knowledge, "get_session_factory", lambda: session_factory)
    args = reindex_knowledge.build_parser().parse_args(["--execute"])
    assert await reindex_knowledge._run(args) == 0
    printed = json.loads(capsys.readouterr().out.strip())
    assert printed["dry_run"] is False
    assert printed["updated"] == printed["total"] > 0
    session.expire_all()
    chunks = await _chunks_for(session, doc_id)
    assert chunks and all(chunk.embedding is not None for chunk in chunks)


def test_cli_requires_exactly_one_mode():
    from scripts import reindex_knowledge

    parser = reindex_knowledge.build_parser()
    for argv in ([], ["--dry-run", "--execute"]):
        with pytest.raises(SystemExit):
            parser.parse_args(argv)
    args = parser.parse_args(["--dry-run", "--all"])
    assert args.dry_run is True and args.execute is False and args.all is True
