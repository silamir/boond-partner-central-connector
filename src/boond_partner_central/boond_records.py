"""Lecture de fiches Boond par la Gateway : vues « information » et recherches.

Les vues ``boond_*_information`` renvoient la fiche JSON:API complète ; les
recherches renvoient une ligne par fiche, ``[type #id] …`` ou, avec ``fields``,
``[#id] | champ: valeur | …``.
"""

import json
import re
from collections.abc import Mapping
from typing import Any, Final

from mcp.types import CallToolResult

from boond_partner_central.agent.boond_gateway import TOOL_PREFIX
from boond_partner_central.review_queue import ToolCaller

_SEARCH_ROW: Final = re.compile(r"^\[(?:([a-z]+) )?#(\d+)\]", re.MULTILINE)


class BoondReadError(RuntimeError):
    """La Gateway Boond a refusé une lecture, ou sa réponse est illisible."""


class BoondWriteError(BoondReadError):
    """La Gateway Boond a refusé une écriture."""


def text_of(result: CallToolResult) -> str:
    return "".join(getattr(block, "text", "") for block in result.content)


async def call(client: ToolCaller, tool: str, arguments: dict[str, Any]) -> str:
    """Texte de la réponse de ``tool`` ; une erreur de l'outil lève ``BoondReadError``."""
    result = await client.call_tool(TOOL_PREFIX + tool, arguments)
    text = text_of(result)
    if result.is_error:
        first = text.strip().splitlines()[:1] or ["sans message"]
        raise BoondReadError(f"{tool} : {first[0][:300]}")
    return text


async def read_record(client: ToolCaller, tool: str, ident: str) -> dict[str, Any]:
    """Fiche ``data`` d'une vue ``boond_*_information``."""
    text = await call(client, tool, {"id": ident})
    try:
        record = json.loads(text)
    except json.JSONDecodeError as error:
        raise BoondReadError(f"{tool} : réponse illisible") from error
    data = record.get("data", record) if isinstance(record, dict) else None
    if not isinstance(data, dict):
        raise BoondReadError(f"{tool} : réponse illisible")
    return data


def attribute(data: Mapping[str, Any], name: str) -> str:
    value = data.get("attributes", {}).get(name)
    return "" if value is None else str(value).strip()


def related(data: Mapping[str, Any], name: str) -> str | None:
    relation = data.get("relationships", {}).get(name) or {}
    target = relation.get("data") if isinstance(relation, dict) else None
    return str(target["id"]) if isinstance(target, dict) and target.get("id") else None


def search_ids(text: str, kind: str) -> list[str]:
    """Identifiants des fiches ``kind`` d'une page de recherche, dans l'ordre."""
    ids = [ident for found, ident in _SEARCH_ROW.findall(text) if found in ("", kind)]
    return list(dict.fromkeys(ids))
