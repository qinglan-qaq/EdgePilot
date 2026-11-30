"""平台页演示数据：补齐六类角色的 Agent 与额外的接入设备。

用法（backend 目录）::

    SEED_PASSWORD='edgepilot-demo' python scripts/seed_demo_platform.py

只通过 HTTP API 写入，幂等：按名称/名称+节点判重，已存在则跳过。
所有记录都带 ``simulated`` 或演示命名，不冒充真实硬件。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from typing import Any

import httpx

DEFAULT_BASE_URL = os.environ.get(
    "EDGEPILOT_API_BASE", "http://127.0.0.1:8000/api/v1"
)

# 六类角色各一个演示 Agent；mock_fixture 复用已有夹具，保证节点执行时不会因为
# 缺夹具而返回空内容。
ROLE_AGENTS = (
    ("演示-Supervisor", "supervisor", "demo_vision", "负责拆解任务并分派给下游 Agent"),
    ("演示-设备接入", "device", "demo_vision", "处理设备上下线与心跳异常"),
    ("演示-诊断", "diagnosis", "demo_vision", "对视觉告警做根因分析"),
    ("演示-运维", "operations", "demo_report", "执行运维动作并汇总结果"),
)

# 额外设备：挂在已存在的节点上，补齐区域覆盖。
EXTRA_DEVICES = (
    ("演示相机-东门大厅", "camera", "东门大厅"),
    ("演示相机-配电间", "camera", "配电间"),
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
        payload = response.json()
        if response.status_code >= 400 or payload.get("code") not in (0, None):
            raise SeedError(f"{method} {path} -> {response.status_code} {payload}")
        return payload.get("data")


async def _login(api: Api, email: str, password: str) -> str:
    data = await api.request(
        "POST", "/auth/login", json={"email": email, "password": password}
    )
    return str(data["access_token"])


async def _ensure_agent(
    admin: Api, name: str, agent_type: str, fixture: str, description: str
) -> bool:
    page = await admin.request("GET", "/agents", params={"page": 1, "size": 100})
    existing = next((item for item in page["items"] if item["name"] == name), None)
    config = {
        "mock_fixture": fixture,
        "simulated": True,
        "description": description,
    }
    if existing is None:
        created = await admin.request(
            "POST",
            "/agents",
            json={
                "name": name,
                "agent_type": agent_type,
                "config": config,
                "status": "active",
            },
        )
        await admin.request("POST", f"/agents/{created['id']}/publish")
        return True
    if existing.get("status") != "active" or existing.get("current_version", 0) < 1:
        await admin.request(
            "PATCH",
            f"/agents/{existing['id']}",
            json={"config": config, "status": "active"},
        )
        await admin.request("POST", f"/agents/{existing['id']}/publish")
        return True
    return False


async def _ensure_device(
    admin: Api, nodes: list[dict], name: str, kind: str, zone: str
) -> bool:
    page = await admin.request("GET", "/devices", params={"page": 1, "size": 100})
    if any(item["name"] == name for item in page["items"]):
        return False
    node = next((item for item in nodes if item["status"] == "online"), None)
    await admin.request(
        "POST",
        "/devices",
        json={
            "node_id": node["id"] if node else None,
            "name": name,
            "kind": kind,
            "status": "online",
            "config": {"zone": zone, "simulated": True, "seed": "seed_demo_platform"},
        },
    )
    return True


async def _main(args: argparse.Namespace) -> dict:
    password = os.environ.get("SEED_PASSWORD")
    if not password:
        raise SeedError("必须设置环境变量 SEED_PASSWORD")

    async with httpx.AsyncClient(base_url=args.base_url, timeout=30.0) as client:
        anonymous = Api(client)
        admin = anonymous.with_token(
            await _login(anonymous, "admin@edgepilot.local", password)
        )

        agents_created = []
        for name, agent_type, fixture, description in ROLE_AGENTS:
            if await _ensure_agent(admin, name, agent_type, fixture, description):
                agents_created.append(name)

        node_page = await admin.request("GET", "/nodes", params={"page": 1, "size": 100})
        devices_created = []
        for name, kind, zone in EXTRA_DEVICES:
            if await _ensure_device(admin, node_page["items"], name, kind, zone):
                devices_created.append(name)

        return {"agents_created": agents_created, "devices_created": devices_created}


def main() -> int:
    parser = argparse.ArgumentParser(description="补齐平台页演示数据")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    args = parser.parse_args()
    try:
        result = asyncio.run(_main(args))
    except (SeedError, httpx.HTTPError) as exc:
        print(f"失败：{exc}", file=sys.stderr)
        return 1
    print(
        f"完成：新增 Agent {len(result['agents_created'])} 个，设备 "
        f"{len(result['devices_created'])} 台"
    )
    for name in result["agents_created"]:
        print(f"  + Agent {name}")
    for name in result["devices_created"]:
        print(f"  + 设备 {name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
