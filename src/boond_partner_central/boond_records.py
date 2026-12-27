"""Read Boond records through the Gateway: "information" views and searches.

The ``boond_*_information`` views return the full JSON:API record; searches return one
line per record, ``[type #id] …`` or, with ``fields``, ``[#id] | field: value | …``.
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
    """The Boond Gateway refused a read, or its response is unreadable."""


class BoondWriteError(BoondReadError):
    """The Boond Gateway refused a write."""


def text_of(result: CallToolResult) -> str:
    return "".join(getattr(block, "text", "") for block in result.content)


async def call(client: ToolCaller, tool: str, arguments: dict[str, Any]) -> str:
    """Return the text of the ``tool`` response; a tool error raises ``BoondReadError``."""
    result = await client.call_tool(TOOL_PREFIX + tool, arguments)
    text = text_of(result)
    if result.is_error:
        first = text.strip().splitlines()[:1] or ["sans message"]
        raise BoondReadError(f"{tool} : {first[0][:300]}")
    return text


async def read_record(client: ToolCaller, tool: str, ident: str) -> dict[str, Any]:
    """Return the ``data`` record of a ``boond_*_information`` view."""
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
    """Return the IDs of the ``kind`` records on a search page, in order."""
    ids = [ident for found, ident in _SEARCH_ROW.findall(text) if found in ("", kind)]
    return list(dict.fromkeys(ids))


async def flag_id(client: ToolCaller, name: str) -> int:
    """Boond identifier of the flag ``name`` (``Settings.accounts_flag``, ``Settings.scope``)."""
    text = await call(client, "boond_flags_search", {"keywords": name})
    found = re.search(rf"^\[flag #(\d+)\] \| {re.escape(name)}$", text, re.MULTILINE)
    if found is None:
        raise BoondReadError(f"flag « {name} » absent de Boond")
    return int(found.group(1))
