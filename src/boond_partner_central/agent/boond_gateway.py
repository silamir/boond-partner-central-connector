"""MCP client for the Boond Gateway, authenticated by AWS signature (SigV4).

The AgentCore Gateway of the Boond MCP server accepts only requests signed
with the credentials of the agent's role (``boond_partner_central.agent.sigv4``).
``boond_gateway`` opens the MCP session; ``list_all_tools`` follows the
pagination of ``tools/list`` (the Gateway returns the tools in several pages).
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import boto3
from mcp import ClientSession
from mcp.types import PaginatedRequestParams, Tool

from boond_partner_central.agent.sigv4 import signed_mcp_session

SERVICE = "bedrock-agentcore"
TIMEOUT_SECONDS = 120.0
TOOL_PREFIX = "boond___"
"""Prefix that the Gateway adds to the tools of the ``boond`` target."""

READ_TOOLS = frozenset(
    {
        "boond_find",
        "boond_application_dictionary",
        "boond_companies_search",
        "boond_companies_get",
        "boond_companies_information",
        "boond_companies_contacts",
        "boond_companies_opportunities",
        "boond_contacts_search",
        "boond_contacts_get",
        "boond_contacts_information",
        "boond_opportunities_search",
        "boond_opportunities_get",
        "boond_opportunities_information",
        "boond_opportunities_actions",
        "boond_actions_search",
        "boond_actions_get",
        "boond_flags_search",
        "boond_flags_get",
        "boond_flags_attached",
    }
)
"""Boond read tools useful for co-sell, given to the agent.

The Gateway does not pass on the MCP annotations (``read_only_hint``), so the
list is explicit. It leaves out the writes (creation, update, flags added or
removed, workflows) and the data unrelated to co-sell (invoices, orders,
purchases, projects). Writes will come with the tasks that need them, behind
the first and second validation.
"""


@asynccontextmanager
async def boond_gateway(
    url: str, session: boto3.Session, region: str
) -> AsyncIterator[ClientSession]:
    """MCP session initialized on the Boond Gateway."""
    async with signed_mcp_session(url, session, SERVICE, region, TIMEOUT_SECONDS) as client:
        yield client


async def list_all_tools(client: ClientSession) -> list[Tool]:
    """All the Gateway tools, page after page."""
    tools: list[Tool] = []
    cursor: str | None = None
    while True:
        params = PaginatedRequestParams(cursor=cursor) if cursor else None
        page = await client.list_tools(params=params)
        tools.extend(page.tools)
        cursor = page.next_cursor
        if not cursor:
            return tools


def read_tools(tools: list[Tool]) -> list[Tool]:
    """The ``READ_TOOLS`` tools among those of the Gateway."""
    return [tool for tool in tools if tool.name.removeprefix(TOOL_PREFIX) in READ_TOOLS]
