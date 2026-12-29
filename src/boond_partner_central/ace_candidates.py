"""Boond opportunities that involve AWS and are not declared in ACE yet.

A Boond opportunity is "AWS" when its tools include the ``aws`` tool of the Boond
``setting.tool`` dictionary (by ID or label, case-insensitive). The Boond search filters
on this tool; the code then drops the opportunities already linked to an ACE opportunity
and those whose declaration is already decided or being written. A declaration still
waiting for the salesperson remains a candidate, with its version, so that it can be
proposed again if the opportunity changes.
"""

import asyncio
import json
import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass, replace
from typing import Any, Final

from mcp.types import CallToolResult

from boond_partner_central.agent.boond_gateway import TOOL_PREFIX
from boond_partner_central.mappings import Action, MappingStore, Ref, State, Subject, boond
from boond_partner_central.review_queue import ToolCaller

AWS_TOOL: Final = "aws"
TOOLS_DICTIONARY: Final = "setting.tool"
PAGE_SIZE: Final = 500
"""Maximum accepted by the Boond MCP server."""
MAX_PAGES: Final = 100
"""Pagination cap of the Boond MCP server."""

_RECORD = re.compile(r"^\[opportunity #(\d+)\](.*)$", re.MULTILINE)
_TITLE = re.compile(r"\| Titre: (.*?)(?: \| |$)")
_TOTAL = re.compile(r"Total: (\d+)")


class BoondSearchError(RuntimeError):
    """The Boond Gateway refused a read, or the "aws" tool cannot be found."""


@dataclass(frozen=True)
class Candidate:
    """Boond opportunity to declare in ACE."""

    opportunity: Ref
    title: str
    pending_version: str | None = None
    """Version of a declaration already proposed and waiting for the salesperson."""
    in_progress: State | None = None
    """State of a declaration validated but not written yet (``undeclared`` with
    ``in_progress``): ``validated`` or ``confirming``."""
    lead: Ref | None = None
    """Partner Central prospect that this opportunity follows."""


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
    """Entry of the ``setting.tool`` dictionary that stands for AWS (tool ``tool``)."""
    names = (entry.get("id"), entry.get("value"))
    wanted = tool.strip().lower()
    return any(str(name).strip().lower() == wanted for name in names if name is not None)


async def aws_tool_ids(client: ToolCaller, tool: str = AWS_TOOL) -> list[str]:
    """IDs of the ``tool`` tool ("aws" by default) in the Boond dictionary."""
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


async def aws_opportunities(
    client: ToolCaller, tool: str = AWS_TOOL, states: Collection[int] = ()
) -> list[Candidate]:
    """All the Boond opportunities that carry the ``tool`` tool, across all pages.

    ``states`` keeps only those in one of these Boond states.
    """
    only = {"opportunityStates": sorted(states)} if states else {}
    tools = await aws_tool_ids(client, tool)
    found: dict[str, Candidate] = {}
    for page in range(1, MAX_PAGES + 1):
        text = await _call(
            client,
            "boond_opportunities_search",
            {"tools": tools, **only, "page": page, "pageSize": PAGE_SIZE},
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
"""Declaration validated, being written, written, refused or in error."""


_IN_PROGRESS = frozenset({State.VALIDATED, State.CONFIRMING})
"""Declaration validated, not written yet: still to declare for the account map."""


def undeclared(
    store: MappingStore, candidates: Iterable[Candidate], *, in_progress: bool = False
) -> list[Candidate]:
    """``candidates`` with neither an ACE link nor a decided declaration (a proposed one stays).

    With ``in_progress``, a declaration validated but not written yet stays too, with its
    state: the account map keeps the account to declare until ACE holds the opportunity.
    A sync leaves it out, so as not to propose it again.
    """
    kept = []
    for candidate in candidates:
        links = [link.partner_central for link in store.links_of(candidate.opportunity)]
        if any(ref.kind == "opportunity" for ref in links):
            continue
        lead = next((ref for ref in links if ref.kind == "lead"), None)
        candidate = replace(candidate, lead=lead)
        proposal = store.get(Subject(candidate.opportunity, Action.OPPORTUNITY_TO_ACE))
        if proposal is None:
            kept.append(candidate)
        elif proposal.state not in _ALREADY_HANDLED:
            kept.append(replace(candidate, pending_version=proposal.version))
        elif in_progress and proposal.state in _IN_PROGRESS:
            kept.append(replace(candidate, in_progress=proposal.state))
    return kept


async def ace_candidates(
    client: ToolCaller,
    store: MappingStore,
    tool: str = AWS_TOOL,
    prospect_states: Collection[int] = (),
) -> list[Candidate]:
    """Boond opportunities of the ``tool`` tool with no ACE link and no decided declaration.

    Those in ``prospect_states`` are prospects, not ACE opportunities yet: left out.
    """
    found = await aws_opportunities(client, tool)
    if prospect_states:
        early = await aws_opportunities(client, tool, prospect_states)
        leads = {candidate.opportunity for candidate in early}
        found = [candidate for candidate in found if candidate.opportunity not in leads]
    return await asyncio.to_thread(undeclared, store, found)
