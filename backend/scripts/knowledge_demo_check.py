"""P0-G 演示验收：用固定问题集请求知识库检索并校验命中。

先启动 API 与 RAG 服务，再在 ``backend`` 目录运行::

    F:/Anaconda_env/edgepilot/python.exe scripts/knowledge_demo_check.py
"""

import asyncio
import json
import os
import time
from pathlib import Path

import httpx

FORBIDDEN_DEGRADED = {"vector_unavailable", "reranker_unavailable"}


async def main():
    base = os.environ.get("EDGEPILOT_API_BASE", "http://127.0.0.1:8000/api/v1")
    email = os.environ.get("EDGEPILOT_ADMIN_EMAIL", "admin@edgepilot.local")
    password = os.environ.get("SEED_PASSWORD", "edgepilot-demo")
    fixture_path = Path(__file__).resolve().parents[1] / "demo/fixtures/knowledge_qa/queries.json"
    queries = json.loads(fixture_path.read_text(encoding="utf-8"))
    async with httpx.AsyncClient(timeout=120) as client:
        login = await client.post(f"{base}/auth/login", json={"email": email, "password": password})
        login.raise_for_status()
        token = login.json()["data"]["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        for q in queries:
            started = time.perf_counter()
            resp = await client.post(f"{base}/knowledge/search", headers=headers, json={"query": q["query"], "top_k": q["top_k"]})
            resp.raise_for_status()
            elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
            data = resp.json()["data"]
            titles = [hit["title"] for hit in data.get("results", [])]
            degraded = data.get("degraded") or []
            ok = any(title in titles for title in q["expected_titles"]) and not (
                set(degraded) & FORBIDDEN_DEGRADED
            )
            print(json.dumps({"query": q["query"], "ok": ok, "top_titles": titles[:3], "degraded": degraded, "strategy": data.get("strategy"), "elapsed_ms": elapsed_ms}, ensure_ascii=False))
            if not ok:
                raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
