"""Opportunités Boond à composante AWS, pas encore déclarées dans ACE (ACE-01).

Une opportunité Boond est « AWS » quand ses outils contiennent l'outil ``aws``
du dictionnaire Boond ``setting.tool`` (identifiant ou libellé, sans tenir
compte de la casse). La recherche Boond filtre sur cet outil ; le code écarte
ensuite les opportunités déjà liées à une opportunité ACE et celles dont la
déclaration est déjà décidée ou en cours d'écriture. Une déclaration encore
en attente du commercial reste candidate, avec sa version, pour être
reproposée si l'opportunité change.
"""

import asyncio
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Final

from mcp.types import CallToolResult

from boond_partner_central.agent.boond_gateway import TOOL_PREFIX
from boond_partner_central.mappings import Action, MappingStore, Ref, State, Subject, boond
from boond_partner_central.review_queue import ToolCaller

AWS_TOOL: Final = "aws"
TOOLS_DICTIONARY: Final = "setting.tool"
PAGE_SIZE: Final = 500
"""Maximum accepté par le serveur MCP Boond."""
MAX_PAGES: Final = 100
"""Plafond de pagination du serveur MCP Boond."""

_RECORD = re.compile(r"^\[opportunity #(\d+)\](.*)$", re.MULTILINE)
_TITLE = re.compile(r"\| Titre: (.*?)(?: \| |$)")
_TOTAL = re.compile(r"Total: (\d+)")


class BoondSearchError(RuntimeError):
    """La Gateway Boond a refusé une lecture, ou l'outil « aws » est introuvable."""


@dataclass(frozen=True)
class Candidate:
    """Opportunité Boond à déclarer dans ACE."""

    opportunity: Ref
    title: str
    pending_version: str | None = None
    """Version d'une déclaration déjà proposée et en attente du commercial."""


def _text(result: CallToolResult) -> str:
    return "".join(getattr(block, "text", "") for block in result.content)


async def _call(client: ToolCaller, tool: str, arguments: dict[str, Any]) -> str:
    result = await client.call_tool(TOOL_PREFIX + tool, arguments)
    text = _text(result)
    if result.is_error:
        first = text.strip().splitlines()[:1] or ["sans message"]
        raise BoondSearchError(f"{tool} : {first[0][:300]}")
    return text


def is_aws_tool(entry: dict[str, Any], tool: str = AWS_TOOL) -> bool:
    """Entrée du dictionnaire ``setting.tool`` qui désigne AWS (outil ``tool``)."""
    names = (entry.get("id"), entry.get("value"))
    wanted = tool.strip().lower()
    return any(str(name).strip().lower() == wanted for name in names if name is not None)


async def aws_tool_ids(client: ToolCaller, tool: str = AWS_TOOL) -> list[str]:
    """Identifiants de l'outil ``tool`` (« aws » par défaut) dans le dictionnaire Boond."""
    text = await _call(client, "boond_application_dictionary", {"dictionaryType": TOOLS_DICTIONARY})
    try:
        entries = json.loads(text)
    except json.JSONDecodeError as error:
        raise BoondSearchError(f"dictionnaire {TOOLS_DICTIONARY} illisible") from error
    ids = [
        str(entry["id"])
        for entry in entries
        if isinstance(entry, dict) and is_aws_tool(entry, tool)
    ]
    if not ids:
        raise BoondSearchError(f"outil « {tool} » absent du dictionnaire {TOOLS_DICTIONARY}")
    return ids


async def aws_opportunities(client: ToolCaller, tool: str = AWS_TOOL) -> list[Candidate]:
    """Toutes les opportunités Boond qui portent l'outil ``tool``, toutes pages."""
    tools = await aws_tool_ids(client, tool)
    found: dict[str, Candidate] = {}
    for page in range(1, MAX_PAGES + 1):
        text = await _call(
            client,
            "boond_opportunities_search",
            {"tools": tools, "page": page, "pageSize": PAGE_SIZE},
        )
        records = _RECORD.findall(text)
        for ident, rest in records:
            title = _TITLE.search(rest)
            found[ident] = Candidate(boond("opportunity", ident), title.group(1) if title else "")
        total = _TOTAL.search(text)
        if len(records) < PAGE_SIZE or total is None or len(found) >= int(total.group(1)):
            break
    return list(found.values())


_ALREADY_HANDLED = frozenset(State) - {State.PROPOSED}
"""Déclaration validée, en cours d'écriture, écrite, refusée ou en erreur."""


def undeclared(store: MappingStore, candidates: Iterable[Candidate]) -> list[Candidate]:
    """``candidates`` sans lien ACE ni déclaration déjà décidée (une proposée reste)."""
    kept = []
    for candidate in candidates:
        if store.links_of(candidate.opportunity):
            continue
        proposal = store.get(Subject(candidate.opportunity, Action.OPPORTUNITY_TO_ACE))
        if proposal is None:
            kept.append(candidate)
        elif proposal.state not in _ALREADY_HANDLED:
            kept.append(
                Candidate(candidate.opportunity, candidate.title, pending_version=proposal.version)
            )
    return kept


async def ace_candidates(
    client: ToolCaller, store: MappingStore, tool: str = AWS_TOOL
) -> list[Candidate]:
    """Opportunités Boond de l'outil ``tool`` sans lien ACE ni déclaration déjà décidée."""
    found = await aws_opportunities(client, tool)
    return await asyncio.to_thread(undeclared, store, found)
