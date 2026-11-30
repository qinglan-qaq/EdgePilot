"""把原创演示手册入库到知识库。

用法（backend 目录）::

    SEED_PASSWORD='edgepilot-demo' python scripts/seed_demo_manuals.py

走真实上传接口（multipart），因此会经过解析、分块与索引流程；
不接 embedding，入库后 ``embedding`` 列为 NULL，检索走字面相似度。
幂等：按标题判重，已存在则跳过。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path
from typing import Any

import httpx

# 允许 `python scripts/seed_demo_manuals.py` 直接运行
sys.path.insert(0, str(Path(__file__).resolve().parent))

from demo_manuals import MANUALS  # noqa: E402

DEFAULT_BASE_URL = os.environ.get(
    "EDGEPILOT_API_BASE", "http://127.0.0.1:8000/api/v1"
)


class SeedError(RuntimeError):
    """可预期的失败；main 只打印消息。"""


class Api:
    def __init__(self, client: httpx.AsyncClient, token: str | None = None) -> None:
        self._client = client
        self._token = token

    def with_token(self, token: str) -> Api:
        return Api(self._client, token)

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        headers = {"Authorization": f"Bearer {self._token}"} if self._token else {}
        response = await self._client.request(method, path, headers=headers, **kwargs)
        try:
            payload = response.json()
        except ValueError as exc:
            raise SeedError(f"{method} {path} -> {response.status_code} 非 JSON 响应") from exc
        if response.status_code >= 400 or payload.get("code") not in (0, None):
            raise SeedError(f"{method} {path} -> {response.status_code} {payload}")
        return payload.get("data")


async def _login(api: Api, email: str, password: str) -> str:
    data = await api.request(
        "POST", "/auth/login", json={"email": email, "password": password}
    )
    return str(data["access_token"])


async def _existing_titles(admin: Api) -> set[str]:
    page = await admin.request(
        "GET", "/knowledge/documents", params={"page": 1, "size": 100}
    )
    return {item.get("title") or "" for item in page.get("items", [])}


async def _upload(admin: Api, filename: str, title: str, text: str) -> dict:
    files = {"file": (filename, text.encode("utf-8"), "text/markdown")}
    return await admin.request(
        "POST",
        "/knowledge/documents",
        files=files,
        data={"title": title},
    )


async def _main(args: argparse.Namespace) -> dict:
    password = os.environ.get("SEED_PASSWORD")
    if not password:
        raise SeedError("必须设置环境变量 SEED_PASSWORD")

    async with httpx.AsyncClient(base_url=args.base_url, timeout=60.0) as client:
        anonymous = Api(client)
        admin = anonymous.with_token(
            await _login(anonymous, "admin@edgepilot.local", password)
        )

        existing = await _existing_titles(admin)
        uploaded: list[dict] = []
        skipped: list[str] = []

        for filename, title, text in MANUALS:
            if title in existing:
                skipped.append(title)
                continue
            result = await _upload(admin, filename, title, text)
            uploaded.append(
                {
                    "title": title,
                    "doc_id": result.get("doc_id"),
                    "chunks": result.get("chunk_count"),
                    "created": result.get("created"),
                }
            )

        return {"uploaded": uploaded, "skipped": skipped}


def main() -> int:
    parser = argparse.ArgumentParser(description="入库原创演示手册")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    args = parser.parse_args()
    try:
        result = asyncio.run(_main(args))
    except (SeedError, httpx.HTTPError) as exc:
        print(f"失败：{exc}", file=sys.stderr)
        return 1

    print(
        f"完成：新增 {len(result['uploaded'])} 篇，"
        f"跳过 {len(result['skipped'])} 篇"
    )
    total_chunks = 0
    for item in result["uploaded"]:
        chunks = item["chunks"] or 0
        total_chunks += chunks
        print(f"  + {item['title']}（{chunks} 分块）")
    print(f"合计新增分块：{total_chunks}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
