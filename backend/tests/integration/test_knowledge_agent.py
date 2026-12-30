from unittest.mock import AsyncMock, patch

import pytest

from tests.conftest import auth_headers


def _fake_ask_result():
    hit = {
        "chunk_id": 1,
        "doc_id": "d1",
        "title": "设备巡检与异常上报手册",
        "source": "manual-device-inspection.md",
        "chunk_no": 1,
        "snippet": "巡检发现异常时需要记录并上报。",
        "score": 0.8,
        "scores": {
            "vector": 0.7,
            "fts": 0.3,
            "trigram": 0.2,
            "rrf": 0.04,
            "rerank": 0.8,
        },
    }
    return {
        "query": "巡检",
        "answer": "应按手册处理 [1]",
        "citations": [hit],
        "results": [hit],
        "retrieved_documents": [hit],
        "degraded": [],
        "strategy": "hybrid_rrf_rerank",
        "embedding_model": "BAAI/bge-large-zh-v1.5",
        "reranker_model": "BAAI/bge-reranker-large",
    }


@pytest.mark.asyncio
async def test_knowledge_agent_test_run_returns_tool_calls_and_retrieval(client, admin_token):
    created = await client.post(
        "/api/v1/agents",
        json={"name": "knowledge-qa-test", "agent_type": "knowledge", "config": {}},
        headers=auth_headers(admin_token),
    )
    assert created.status_code == 200
    agent_id = created.json()["data"]["id"]

    with patch(
        "app.services.knowledge_service.KnowledgeService.ask",
        new=AsyncMock(return_value=_fake_ask_result()),
    ):
        resp = await client.post(
            f"/api/v1/agents/{agent_id}/test",
            json={"task": {"query": "巡检", "top_k": 3}},
            headers=auth_headers(admin_token),
        )

    assert resp.status_code == 200
    body = resp.json()["data"]
    assert body["status"] == "succeeded"
    assert body["output"]["answer"] == "应按手册处理 [1]"
    assert body["tool_calls"][0]["tool"] == "search_knowledge_base"
    assert body["tool_calls"][0]["arguments"] == {"query": "巡检", "top_k": 3}
    assert body["retrieval"]["results"][0]["scores"]["vector"] == 0.7
    assert body["retrieval"]["strategy"] == "hybrid_rrf_rerank"


@pytest.mark.asyncio
async def test_knowledge_agent_test_run_requires_query(client, admin_token):
    created = await client.post(
        "/api/v1/agents",
        json={"name": "knowledge-qa-empty-task", "agent_type": "knowledge", "config": {}},
        headers=auth_headers(admin_token),
    )
    assert created.status_code == 200
    agent_id = created.json()["data"]["id"]
    with patch(
        "app.services.knowledge_service.KnowledgeService.ask",
        new=AsyncMock(),
    ) as mocked:
        resp = await client.post(
            f"/api/v1/agents/{agent_id}/test",
            json={"task": {}},
            headers=auth_headers(admin_token),
        )
    body = resp.json()["data"]
    assert resp.status_code == 200
    assert body["status"] == "failed"
    assert body["error"] == "query_required"
    assert body["tool_calls"] == []
    mocked.assert_not_called()
