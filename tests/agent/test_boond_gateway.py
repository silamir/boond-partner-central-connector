import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast

import boto3
import pytest
from mcp.types import PaginatedRequestParams, Tool

from boond_partner_central.agent import boond_gateway as gateway
from boond_partner_central.agent.boond_gateway import list_all_tools, read_tools

URL = "https://gateway.example.com/mcp"


def tool(name: str) -> Tool:
    return Tool(name=name, input_schema={"type": "object", "properties": {}})


def test_only_allowlisted_read_tools_are_kept() -> None:
    tools = [
        tool("boond___boond_opportunities_search"),
        tool("boond___boond_opportunities_update"),
        tool("boond___boond_flags_attach"),
        tool("boond___boond_companies_invoices"),
        tool("boond___boond_workflow_relance_devis"),
        tool("boond___boond_find"),
    ]
    assert [t.name for t in read_tools(tools)] == [
        "boond___boond_opportunities_search",
        "boond___boond_find",
    ]


def test_allowlist_has_no_write_verb() -> None:
    for name in gateway.READ_TOOLS:
        assert not name.endswith(("_create", "_update", "_attach", "_detach"))
        assert "_workflow_" not in name


class Pages:
    def __init__(self) -> None:
        self.cursors: list[str | None] = []

    async def list_tools(self, *, params: PaginatedRequestParams | None = None) -> Any:
        cursor = params.cursor if params else None
        self.cursors.append(cursor)
        if cursor is None:
            return SimpleNamespace(tools=[tool("a")], next_cursor="page-2")
        return SimpleNamespace(tools=[tool("b")], next_cursor=None)


def test_all_pages_of_tools_are_listed() -> None:
    pages = Pages()
    tools = asyncio.run(list_all_tools(cast(Any, pages)))
    assert [t.name for t in tools] == ["a", "b"]
    assert pages.cursors == [None, "page-2"]


def test_gateway_session_is_signed_for_agentcore(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    @asynccontextmanager
    async def signed(
        url: str, session: boto3.Session, service: str, region: str, timeout: float
    ) -> AsyncIterator[str]:
        seen.update(url=url, service=service, region=region, timeout=timeout)
        yield "client"

    monkeypatch.setattr(gateway, "signed_mcp_session", signed)

    async def open_session() -> Any:
        async with gateway.boond_gateway(URL, boto3.Session(), "us-east-1") as client:
            return client

    assert asyncio.run(open_session()) == "client"
    assert seen == {
        "url": URL,
        "service": "bedrock-agentcore",
        "region": "us-east-1",
        "timeout": gateway.TIMEOUT_SECONDS,
    }
