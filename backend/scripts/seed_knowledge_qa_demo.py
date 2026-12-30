import asyncio
import uuid

from sqlalchemy import select

from app.core.config import get_settings
from app.core.tenancy import set_tenant_id
from app.db import get_session_factory
from app.models.agent import Agent, AgentToolBinding
from app.models.tool import Tool
from app.tools.builtin.knowledge import SEARCH_INPUT_SCHEMA, SEARCH_OUTPUT_SCHEMA


async def main():
    tenant = uuid.UUID(get_settings().tenant_default_id)
    set_tenant_id(tenant)
    async with get_session_factory()() as session:
        tool = await session.scalar(select(Tool).where(Tool.tenant_id == tenant, Tool.tool_id == "search_knowledge_base"))
        if tool is None:
            tool = Tool(
                tenant_id=tenant,
                tool_id="search_knowledge_base",
                name="知识库检索",
                description="检索本租户知识库并返回片段和相关分数",
                source="local",
                input_schema=SEARCH_INPUT_SCHEMA,
                output_schema=SEARCH_OUTPUT_SCHEMA,
                permission_scope="read",
                timeout_ms=10000,
                max_retries=1,
                side_effect=False,
                enabled=True,
            )
            session.add(tool)
            await session.flush()
        agent = await session.scalar(select(Agent).where(Agent.tenant_id == tenant, Agent.name == "knowledge-qa"))
        if agent is None:
            agent = Agent(
                tenant_id=tenant,
                name="knowledge-qa",
                agent_type="knowledge",
                config={"system_prompt": "你是知识库问答助手，只依据检索证据回答并标注引用。"},
                status="active",
            )
            session.add(agent)
            await session.flush()
            session.add(AgentToolBinding(tenant_id=tenant, agent_id=agent.id, tool_id=tool.id))
        await session.commit()


if __name__ == "__main__":
    asyncio.run(main())
