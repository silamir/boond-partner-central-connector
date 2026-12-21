"""Outil pipeline_gaps : écarts Boond ↔ ACE en lecture seule (HYG-01)."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

import pytest
from anthropic.lib.tools import ToolError
from boond_fakes import FakeBoond
from botocore.exceptions import ClientError
from partner import BOOND_STATES

from boond_partner_central.agent.hygiene_tools import hygiene_tools
from boond_partner_central.mappings import Action, MappingStore, Subject, boond, partner_central

if TYPE_CHECKING:
    from types_boto3_dynamodb.service_resource import Table

NOW = datetime(2026, 12, 18, 9, tzinfo=UTC)


class Reader:
    def __init__(self, summaries: list[dict[str, Any]] | Exception) -> None:
        self.summaries = summaries

    def list_opportunities(self, *args: Any) -> list[dict[str, Any]]:
        if isinstance(self.summaries, Exception):
            raise self.summaries
        return self.summaries


def summary(ident: str, stage: str, days_ago: int) -> dict[str, Any]:
    return {
        "Id": ident,
        "LastModifiedDate": NOW - timedelta(days=days_ago),
        "LifeCycle": {"Stage": stage, "TargetCloseDate": "2027-02-15"},
        "Project": {"ExpectedCustomerSpend": [{"Amount": "5000"}]},
    }


def call(reader: Reader, store: MappingStore, boond_api: FakeBoond) -> Any:
    (tool,) = hygiene_tools(cast(Any, reader), store, boond_api, BOOND_STATES, now=lambda: NOW)
    assert tool.name == "pipeline_gaps"
    return json.loads(asyncio.run(cast(Any, tool.call({}))))


def test_pipeline_gaps_lists_only_opportunities_with_gaps(table: "Table") -> None:
    store = MappingStore(table)
    subject = Subject(boond("opportunity", 2987), Action.OPPORTUNITY_TO_ACE)
    target = partner_central("opportunity", "O1")
    store.propose(subject, "v1", target=target)
    store.validate(subject, "v1", "boond:action:1")
    store.mark_written(subject, "v1", target)
    boond_api = FakeBoond()
    boond_api.opportunity_details(
        2987, state=24, closingDate="2027-02-15", updateDate=NOW.isoformat()
    )
    reader = Reader([summary("O1", "Qualified", 2), summary("O2", "Prospect", 3)])
    assert call(reader, store, boond_api) == {
        "compared": 1,
        "ace_opportunities": 2,
        "dormant_after_days": 30,
        "with_gaps": [
            {
                "ace": "pc#opportunity#O1",
                "ace_stage": "Qualified",
                "boond": "boond#opportunity#2987",
                "boond_state": "5a. Sold (Vendu)",
                "gaps": [{"kind": "stage", "boond": "Launched", "ace": "Qualified"}],
            }
        ],
    }


def test_an_unlinked_dormant_opportunity_has_no_boond_side(table: "Table") -> None:
    found = call(Reader([summary("O2", "Prospect", 40)]), MappingStore(table), FakeBoond())
    (pair,) = found["with_gaps"]
    assert pair["boond"] is None and pair["boond_state"] is None
    assert pair["gaps"] == [{"kind": "dormant", "boond": None, "ace": "2026-11-08"}]


def test_a_partner_central_failure_is_reported(table: "Table") -> None:
    error = ClientError(
        {"Error": {"Code": "ThrottlingException", "Message": "lent"}}, "ListOpportunities"
    )
    with pytest.raises(ToolError, match="comparaison impossible"):
        call(Reader(error), MappingStore(table), FakeBoond())
