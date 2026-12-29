"""Claude's tools for leads: candidates and proposal."""

import asyncio
import json
from typing import TYPE_CHECKING, Any, cast

import pytest
from anthropic.lib.tools import BetaAsyncFunctionTool, ToolError
from boond_fakes import FakeBoond
from lead_fakes import FakeLeadReader, engagement, prospecting

from boond_partner_central.agent.lead_tools import lead_tools_for
from boond_partner_central.agent.tools import Proposals
from boond_partner_central.mappings import (
    Action,
    MappingStore,
    State,
    Subject,
    boond,
    partner_central,
)
from boond_partner_central.review_queue import BoondReviewQueue

if TYPE_CHECKING:
    from types_boto3_dynamodb.service_resource import Table

    from boond_partner_central.partner_central_reader import PartnerCentralReader

LEAD = partner_central("lead", "eng-1")
SUMMARY = "Lead chaud, besoin data clair : à reprendre dans Boond."


def tools(
    table: "Table", boond_api: FakeBoond, reader: FakeLeadReader, *, dry_run: bool = False
) -> tuple[Proposals, dict[str, BetaAsyncFunctionTool[Any]]]:
    proposals = Proposals(
        MappingStore(table),
        dry_run=dry_run,
        queue=BoondReviewQueue(boond_api),
        validator=boond("resource", 1),
    )
    found = lead_tools_for(proposals, cast("PartnerCentralReader", reader), boond_api)
    return proposals, {tool.name: tool for tool in found}


def call(tool: BetaAsyncFunctionTool[Any], **arguments: Any) -> Any:
    return asyncio.run(cast(Any, tool.call(arguments)))


def test_lead_candidates_show_leads_enrichment_and_boond_matches(table: "Table") -> None:
    boond_api = FakeBoond()
    boond_api.company(1, name="Fictive Industrie", email1="info@fictive-industrie.example")
    reader = FakeLeadReader(
        engagement(prospecting=prospecting(SolutionScore="High")),
        engagement(
            "eng-2",
            modified="2026-12-01T00:00:00+00:00",
            company="Autre Fictive",
            website="autre-fictive.example",
            contact={"FirstName": "Luc", "LastName": "Autre"},
        ),
        invitations=2,
    )
    _, found = tools(table, boond_api, reader)

    answer = json.loads(call(found["lead_candidates"], limit=5))

    assert answer["aws_invitations_pending"] == 2
    first, second = answer["leads"]
    assert (first["source"], second["source"]) == ("pc#lead#eng-1", "pc#lead#eng-2")
    assert first["contact"] == "Jeanne Fictive, DSI"
    assert first["motion"].startswith("Co-vente avec AWS")
    assert first["enrichment"][0] == "Scores AWS : solution High"
    assert first["boond_matches"] == [
        {
            "company": "boond#company#1",
            "name": "Fictive Industrie",
            "score": 0.95,
            "certain": True,
            "reasons": ["même domaine fictive-industrie.example", "noms proches (1.00)"],
        }
    ]
    assert second["boond_matches"] == []


def test_lead_candidates_report_reading_problems(table: "Table") -> None:
    boond_api = FakeBoond()
    boond_api.errors["boond_companies_search"] = "503 Boond indisponible"
    _, found = tools(table, boond_api, FakeLeadReader(engagement()))
    with pytest.raises(ToolError, match="lecture impossible : boond_companies_search : 503"):
        call(found["lead_candidates"])
    with pytest.raises(ToolError, match="limit"):
        call(found["lead_candidates"], limit=0)


def test_propose_lead_chooses_the_safest_company_and_posts_the_plan(table: "Table") -> None:
    boond_api = FakeBoond()
    company = boond_api.company(
        1, name="Fictive Industrie", email1="info@fictive-industrie.example"
    )
    boond_api.contact(10, 1, firstName="Marc", lastName="Fictive", email1="")
    proposals, found = tools(table, boond_api, FakeLeadReader(engagement()))

    answer = call(found["propose_lead"], source=LEAD.key, summary=SUMMARY)

    assert answer.startswith("Proposition en attente de décision")
    proposal = proposals.store.get(Subject(LEAD, Action.LEAD_TO_BOOND))
    assert proposal is not None and proposal.state is State.PROPOSED
    assert (proposal.target, proposal.score) == (company, 0.95)
    (action,) = boond_api.actions.values()
    assert action["arguments"]["contactId"] == "10"  # on a contact of the chosen company
    text = action["arguments"]["text"]
    assert SUMMARY in text
    assert "rattacher le lead à la société Boond 1 « Fictive Industrie » (rapprochement sûr" in text


def test_propose_lead_new_company_on_the_validator_record(table: "Table") -> None:
    boond_api = FakeBoond()
    boond_api.company(1, name="Fictive Industrie", website="autre-fictive.example")  # same name
    proposals, found = tools(table, boond_api, FakeLeadReader(engagement()))

    call(found["propose_lead"], source=LEAD.key, summary=SUMMARY, company="new")

    proposal = proposals.store.get(Subject(LEAD, Action.LEAD_TO_BOOND))
    assert proposal is not None and proposal.target is None
    (action,) = boond_api.actions.values()
    assert action["arguments"]["resourceId"] == "1"
    assert "- Société : créer « Fictive Industrie SAS »" in action["arguments"]["text"]


def test_propose_lead_with_a_company_chosen_by_claude(table: "Table") -> None:
    boond_api = FakeBoond()
    chosen = boond_api.company(5, name="FI Groupe")
    proposals, found = tools(table, boond_api, FakeLeadReader(engagement()), dry_run=True)

    answer = call(found["propose_lead"], source=LEAD.key, summary=SUMMARY, company=chosen.key)

    assert answer.startswith("Proposition notée. Run à blanc")
    (recorded,) = proposals.recorded
    assert recorded["target"] == chosen.key and recorded["score"] < 0.5
    assert boond_api.actions == {}


def test_propose_lead_without_any_boond_company_creates_one(table: "Table") -> None:
    proposals, found = tools(table, FakeBoond(), FakeLeadReader(engagement()), dry_run=True)
    call(found["propose_lead"], source=LEAD.key, summary=SUMMARY)
    assert proposals.recorded[0]["target"] is None


def test_propose_lead_reports_bad_references_and_reading_problems(table: "Table") -> None:
    boond_api = FakeBoond()
    _, found = tools(table, boond_api, FakeLeadReader(engagement()))
    propose = found["propose_lead"]
    with pytest.raises(ToolError, match="un lead Partner Central"):
        call(propose, source="boond#company#1", summary=SUMMARY)
    with pytest.raises(ToolError, match="lecture du lead impossible"):
        call(propose, source="pc#lead#eng-9", summary=SUMMARY)
    with pytest.raises(ToolError, match="une société Boond"):
        call(propose, source=LEAD.key, summary=SUMMARY, company="boond#contact#3")
    with pytest.raises(ToolError, match="lecture Boond impossible"):
        call(propose, source=LEAD.key, summary=SUMMARY, company="boond#company#404")


@pytest.mark.parametrize("created_from_boond", [True, False])
def test_the_prospect_of_a_boond_lead_is_not_taken_back(
    table: "Table", created_from_boond: bool
) -> None:
    lead, opportunity = engagement(), boond("opportunity", 3000)
    boond_api = FakeBoond()
    proposals, found = tools(table, boond_api, FakeLeadReader(lead))
    if created_from_boond:
        lead["Contexts"][0]["Payload"]["Lead"]["Interactions"][-1]["SourceId"] = "AO3000"
    else:
        subject = Subject(opportunity, Action.OPPORTUNITY_TO_LEAD)
        proposals.store.propose(subject, "v1")
        proposals.store.validate(subject, "v1", "policy:test")
        proposals.store.mark_written(subject, "v1", LEAD)
    with pytest.raises(ToolError, match="déjà suivi dans Boond"):
        call(found["propose_lead"], source=LEAD.key, summary=SUMMARY)
    assert boond_api.actions == {}
