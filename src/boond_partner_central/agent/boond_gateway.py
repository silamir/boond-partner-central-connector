"""Client MCP de la Gateway Boond, authentifié par signature AWS (SigV4).

La Gateway AgentCore du serveur MCP Boond n'accepte que des requêtes signées
avec les identifiants du rôle de l'agent (``boond_partner_central.agent.sigv4``).
``boond_gateway`` ouvre la session MCP ; ``list_all_tools`` suit la pagination
de ``tools/list`` (la Gateway renvoie les outils en plusieurs pages).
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
"""Préfixe que la Gateway ajoute aux outils de la cible ``boond``."""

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
"""Outils Boond en lecture utiles au co-sell, donnés à l'agent.

La Gateway ne transmet pas les annotations MCP (``read_only_hint``) : la liste
est donc explicite. Elle écarte les écritures (création, modification, flags
posés ou retirés, workflows) et les données sans rapport avec le co-sell
(factures, commandes, achats, projets). Les écritures arriveront avec les
tâches qui en ont besoin, derrière la double validation.
"""


@asynccontextmanager
async def boond_gateway(
    url: str, session: boto3.Session, region: str
) -> AsyncIterator[ClientSession]:
    """Session MCP initialisée sur la Gateway Boond."""
    async with signed_mcp_session(url, session, SERVICE, region, TIMEOUT_SECONDS) as client:
        yield client


async def list_all_tools(client: ClientSession) -> list[Tool]:
    """Tous les outils de la Gateway, page après page."""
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
    """Les outils de ``READ_TOOLS`` parmi ceux de la Gateway."""
    return [tool for tool in tools if tool.name.removeprefix(TOOL_PREFIX) in READ_TOOLS]
