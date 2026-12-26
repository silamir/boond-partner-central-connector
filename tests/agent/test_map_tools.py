"""account_map tool: account map, read only."""

import asyncio
import json
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any, cast

import pytest
from anthropic.lib.tools import ToolError
from boond_fakes import FakeBoond
from partner import DEMO_SETTINGS

from boond_partner_central.account_sources import Sources
from boond_partner_central.agent import map_tools as tools_module
from boond_partner_central.agent.map_tools import AccountMaps, map_tools
from boond_partner_central.mappings import MappingStore

if TYPE_CHECKING:
    from types_boto3_dynamodb.service_resource import Table


class Reader:
    catalog = "Sandbox"

    def list_opportunities(self) -> list[dict[str, Any]]:
        return []

    def list_leads(self) -> list[dict[str, Any]]:
        return []

    def list_customer_accounts(self) -> list[dict[str, Any]]:
        return []


def call(
    boond_api: FakeBoond, table: "Table", monkeypatch: pytest.MonkeyPatch, **arguments: str
) -> Any:
    monkeypatch.setattr(tools_module, "today", lambda: date(2026, 12, 18))
    maps = AccountMaps(Sources(boond_api, cast(Any, Reader()), MappingStore(table)), DEMO_SETTINGS)
    (tool,) = map_tools(maps)
    assert tool.name == "account_map"
    return asyncio.run(cast(Any, tool.call(arguments)))


@pytest.fixture
def eole() -> FakeBoond:
    boond_api = FakeBoond()
    boond_api.company(7544, name="Eole Conseil", website="https://www.eole.example", flags=[3])
    boond_api.open_opportunity(2989, "Refonte de l'intranet", company=7544, flags=(3,))
    return boond_api


def test_account_map_returns_the_classified_accounts(
    eole: FakeBoond, table: "Table", monkeypatch: pytest.MonkeyPatch
) -> None:
    found = json.loads(call(eole, table, monkeypatch))
    assert found["scope"] == "flag DEMO" and found["generated_on"] == "2026-12-18"
    (account,) = found["accounts"]
    assert (account["name"], account["status"]) == ("Eole Conseil", "no_signal")


def test_account_map_renders_the_markdown_report(
    eole: FakeBoond, table: "Table", monkeypatch: pytest.MonkeyPatch
) -> None:
    report = call(eole, table, monkeypatch, output="markdown")
    assert report.startswith("# Carte des comptes co-sell AWS")
    assert "| Eole Conseil | Chercher une composante AWS" in report


def test_the_map_is_built_once_per_run(eole: FakeBoond, table: "Table") -> None:
    maps = AccountMaps(Sources(eole, cast(Any, Reader()), MappingStore(table)), DEMO_SETTINGS)

    async def twice() -> None:
        first, second = await asyncio.gather(maps.get(), maps.get())
        assert first is second

    asyncio.run(twice())
    assert [tool for tool, _ in eole.calls].count("boond_flags_search") == 1


def test_a_boond_error_becomes_a_tool_error(
    table: "Table", monkeypatch: pytest.MonkeyPatch
) -> None:
    boond_api = FakeBoond()
    boond_api.errors["boond_flags_search"] = "BoondManager API 503"
    with pytest.raises(ToolError, match="carte des comptes impossible"):
        call(boond_api, table, monkeypatch)


def test_the_map_is_dated_in_utc() -> None:
    assert tools_module.today() == datetime.now(UTC).date()
