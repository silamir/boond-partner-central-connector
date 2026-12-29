import asyncio
import json
from typing import TYPE_CHECKING, Any, cast

import pytest
from agent_fakes import FakeReader
from anthropic.lib.tools import BetaAsyncFunctionTool, ToolError
from boond_fakes import FakeBoond
from mcp.shared.exceptions import MCPError

from boond_partner_central.agent.partner_central_agent import (
    PartnerCentralAgentError,
    PendingWrite,
    Reply,
    Status,
)
from boond_partner_central.agent.tools import (
    Proposals,
    assistant_tools,
    candidate_tools,
    mapping_tools,
    partner_central_tools,
)
from boond_partner_central.mappings import Action, MappingStore, Subject, boond, partner_central
from boond_partner_central.review_queue import BoondReviewQueue
from boond_partner_central.scope import Perimeter
from boond_partner_central.settings import Scope

if TYPE_CHECKING:
    from types_boto3_dynamodb.service_resource import Table


def by_name(tools: list[BetaAsyncFunctionTool[Any]]) -> dict[str, BetaAsyncFunctionTool[Any]]:
    return {tool.name: tool for tool in tools}


def call(tool: BetaAsyncFunctionTool[Any], **arguments: Any) -> Any:
    return asyncio.run(cast(Any, tool.call(arguments)))


@pytest.fixture
def reader() -> FakeReader:
    return FakeReader()


@pytest.fixture
def pc(reader: FakeReader) -> dict[str, BetaAsyncFunctionTool[Any]]:
    return by_name(partner_central_tools(cast(Any, reader)))


def test_partner_central_tools_return_compact_json_with_iso_dates(
    pc: dict[str, BetaAsyncFunctionTool[Any]], reader: FakeReader
) -> None:
    found = json.loads(call(pc["pc_list_opportunities"], limit=5, stages=["Prospect"]))
    assert found == [{"Id": "O1", "LastModifiedDate": "2026-12-01T09:30:00+00:00"}]
    assert reader.calls == [("list_opportunities", ["Prospect"], 5)]


def test_each_partner_central_tool_calls_its_reader_method(
    pc: dict[str, BetaAsyncFunctionTool[Any]], reader: FakeReader
) -> None:
    call(pc["pc_get_opportunity"], identifier="O1")
    call(pc["pc_get_aws_view"], identifier="O1")
    call(pc["pc_list_leads"], limit=3)
    call(pc["pc_get_lead"], identifier="eng-1")
    assert reader.calls == [
        ("get_opportunity", "O1"),
        ("get_aws_opportunity_summary", "O1"),
        ("list_leads", 3),
        ("get_lead", "eng-1"),
    ]


@pytest.mark.parametrize("limit", [0, 101])
def test_list_limits_are_bounded(pc: dict[str, BetaAsyncFunctionTool[Any]], limit: int) -> None:
    with pytest.raises(ToolError, match="limit"):
        call(pc["pc_list_leads"], limit=limit)


OPPORTUNITY = boond("opportunity", 7)
ACE = partner_central("opportunity", "O123")


def proposals_for(
    table: "Table", *, dry_run: bool, boond_api: FakeBoond | None = None
) -> Proposals:
    return Proposals(
        MappingStore(table),
        dry_run=dry_run,
        queue=BoondReviewQueue(boond_api) if boond_api else None,
        validator=boond("resource", 1),
    )


SUMMARY = "Déclarer « Plateforme data » dans ACE : 180 k€, clôture le 15/03."


def test_dry_run_records_the_proposal_and_writes_nothing(table: "Table") -> None:
    boond_api = FakeBoond()
    proposals = proposals_for(table, dry_run=True, boond_api=boond_api)
    propose = by_name(mapping_tools(proposals))["propose"]
    answer = call(
        propose,
        action="opportunity_to_ace",
        source=OPPORTUNITY.key,
        source_version="2026-12-01",
        summary=SUMMARY,
        match={"target": partner_central("opportunity", "O1").key, "score": 0.9},
    )
    assert "à blanc" in answer
    assert proposals.recorded == [
        {
            "action": "opportunity_to_ace",
            "source": "boond#opportunity#7",
            "version": "2026-12-01",
            "target": "pc#opportunity#O1",
            "score": 0.9,
            "summary": SUMMARY,
            "ace": None,
        }
    ]
    assert table.scan()["Count"] == 0
    assert boond_api.calls == []


def test_a_proposal_is_stored_and_posted_in_boond_once_per_version(table: "Table") -> None:
    boond_api = FakeBoond()
    proposals = proposals_for(table, dry_run=False, boond_api=boond_api)
    propose = by_name(mapping_tools(proposals))["propose"]
    arguments = {
        "action": "account_mapping",
        "source": boond("company", 42).key,
        "source_version": "v1",
        "summary": "Rapprocher la société du compte Partner Central acc-1.",
        "match": {"target": partner_central("account", "acc-1").key, "score": 0.8},
    }
    assert call(propose, **arguments) == (
        "Proposition en attente de décision sur l'action Boond boond#action#100."
    )
    assert call(propose, **arguments) == (
        "Proposition en attente de décision sur l'action Boond boond#action#100."
    )
    stored = proposals.store.get(Subject(boond("company", 42), Action.ACCOUNT_MAPPING))
    assert stored is not None
    assert stored.target == partner_central("account", "acc-1")
    assert stored.review == boond("action", 100)
    assert boond_api.actions["100"]["arguments"]["resourceId"] == "1"
    assert [r["score"] for r in proposals.recorded] == [0.8, 0.8]


def test_a_proposal_without_boond_record_is_reviewed_on_the_validator_record(
    table: "Table",
) -> None:
    boond_api = FakeBoond()
    propose = by_name(mapping_tools(proposals_for(table, dry_run=False, boond_api=boond_api)))[
        "propose"
    ]
    call(
        propose,
        action="account_mapping",
        source=partner_central("account", "acc-1").key,
        source_version="v1",
        summary="Compte client sans société Boond connue.",
    )
    assert boond_api.actions["100"]["arguments"]["resourceId"] == "1"


def test_leads_are_proposed_with_propose_lead(table: "Table") -> None:
    propose = by_name(mapping_tools(proposals_for(table, dry_run=False)))["propose"]
    with pytest.raises(ToolError, match="appelle propose_lead"):
        call(
            propose,
            action="lead_to_boond",
            source=partner_central("lead", "eng-1").key,
            source_version="v1",
            summary="Créer la société et le contact du lead.",
        )


def test_companies_are_sent_to_partner_central_by_batch_only(table: "Table") -> None:
    propose = by_name(mapping_tools(proposals_for(table, dry_run=False)))["propose"]
    with pytest.raises(ToolError, match="par lot"):
        call(
            propose,
            action="account_to_pc",
            source=boond("company", 42).key,
            source_version="v1",
            summary="Déclarer la société comme compte client.",
        )


def test_a_decided_proposal_is_not_posted_again(table: "Table") -> None:
    boond_api = FakeBoond()
    proposals = proposals_for(table, dry_run=False, boond_api=boond_api)
    subject = Subject(OPPORTUNITY, Action.OPPORTUNITY_TO_ACE)
    proposals.store.propose(subject, "v1")
    proposals.store.refuse(subject, "v1", "boond:action:9")
    propose = by_name(mapping_tools(proposals))["propose"]
    answer = call(
        propose,
        action="opportunity_to_ace",
        source=OPPORTUNITY.key,
        source_version="v2",
        summary=SUMMARY,
        match={"target": ACE.key},
    )
    assert answer.startswith("Rien de changé")
    assert boond_api.actions == {}


def test_invalid_action_or_reference_is_reported_to_claude(table: "Table") -> None:
    propose = by_name(mapping_tools(proposals_for(table, dry_run=False)))["propose"]
    common = {"source_version": "v1", "summary": SUMMARY}
    with pytest.raises(ToolError, match="action inconnue"):
        call(propose, action="delete_all", source=OPPORTUNITY.key, **common)
    with pytest.raises(ToolError, match="référence invalide"):
        call(propose, action="opportunity_to_ace", source="boond#7", **common)
    with pytest.raises(ToolError, match="référence invalide"):
        call(
            propose,
            action="lead_to_boond",
            source=partner_central("lead", "eng-1").key,
            match={"target": "boond#42"},
            **common,
        )


def test_review_problems_are_reported_to_claude(table: "Table") -> None:
    no_queue = by_name(mapping_tools(proposals_for(table, dry_run=False)))["propose"]
    arguments = {
        "action": "opportunity_to_ace",
        "source": OPPORTUNITY.key,
        "source_version": "v1",
        "summary": SUMMARY,
        "match": {"target": ACE.key},
    }
    with pytest.raises(ToolError, match="file de validation Boond indisponible"):
        call(no_queue, **arguments)
    boond_api = FakeBoond()
    boond_api.errors["boond_actions_create"] = "503 Boond indisponible"
    failing = by_name(mapping_tools(proposals_for(table, dry_run=False, boond_api=boond_api)))[
        "propose"
    ]
    with pytest.raises(ToolError, match="non posée dans Boond : boond_actions_create : 503"):
        call(failing, **arguments)
    without_validator = Proposals(
        MappingStore(table), dry_run=False, queue=BoondReviewQueue(FakeBoond())
    )
    account = by_name(mapping_tools(without_validator))["propose"]
    with pytest.raises(ToolError, match="aucune ressource"):
        unmatched = {key: value for key, value in arguments.items() if key != "match"}
        call(account, **{**unmatched, "action": "account_mapping", "source": "pc#account#acc-1"})


def test_mappings_of_lists_written_links(table: "Table") -> None:
    store = MappingStore(table)
    subject = Subject(OPPORTUNITY, Action.OPPORTUNITY_TO_ACE)
    store.propose(subject, "v1", score=1.0)
    store.validate(subject, "v1", actor="alliance@example.com")
    store.mark_written(subject, "v1", target=ACE)
    mappings_of = by_name(mapping_tools(Proposals(store, dry_run=True)))["mappings_of"]
    found = json.loads(call(mappings_of, ref=ACE.key))
    assert [(link["boond"], link["pc"], link["score"]) for link in found["links"]] == [
        ("boond#opportunity#7", "pc#opportunity#O123", 1.0)
    ]
    assert found["pending"] == []


def test_mappings_of_shows_pending_proposals_on_either_side(table: "Table") -> None:
    store = MappingStore(table)
    store.propose(Subject(OPPORTUNITY, Action.OPPORTUNITY_TO_ACE), "v1", score=0.9, target=ACE)
    store.propose(Subject(boond("company", 42), Action.ACCOUNT_MAPPING), "v2")
    refused = Subject(boond("opportunity", 8), Action.OPPORTUNITY_TO_ACE)
    store.propose(refused, "v1", target=ACE)
    store.refuse(refused, "v1", "boond:action:100")
    mappings_of = by_name(mapping_tools(Proposals(store, dry_run=True)))["mappings_of"]
    pending = {
        "action": "opportunity_to_ace",
        "source": OPPORTUNITY.key,
        "target": ACE.key,
        "state": "proposed",
        "version": "v1",
    }
    assert json.loads(call(mappings_of, ref=ACE.key))["pending"] == [pending]
    assert json.loads(call(mappings_of, ref=OPPORTUNITY.key))["pending"] == [pending]
    (company,) = json.loads(call(mappings_of, ref="boond#company#42"))["pending"]
    assert company["target"] is None


@pytest.mark.parametrize(
    ("action", "source", "target"),
    [
        ("opportunity_to_ace", "pc#opportunity#O123", "boond#opportunity#7"),
        ("opportunity_to_ace", "boond#company#7", "pc#opportunity#O123"),
        ("account_mapping", "pc#account#acc-1", "boond#company#42"),
        ("pipeline_update", "pc#opportunity#O123", "boond#opportunity#7"),
    ],
)
def test_a_match_always_starts_from_boond(
    table: "Table", action: str, source: str, target: str
) -> None:
    propose = by_name(mapping_tools(proposals_for(table, dry_run=True)))["propose"]
    with pytest.raises(ToolError, match="part de Boond"):
        call(
            propose,
            action=action,
            source=source,
            source_version="v1",
            summary="Même paire, autre sens.",
            match={"target": target, "score": 0.9},
        )


def test_a_pipeline_update_targets_the_ace_opportunity(table: "Table") -> None:
    propose = by_name(mapping_tools(proposals_for(table, dry_run=True)))["propose"]
    with pytest.raises(ToolError, match=r"match\.target"):
        call(
            propose,
            action="pipeline_update",
            source="boond#opportunity#7",
            source_version="v1",
            summary="Étape à corriger.",
        )


class FakeAssistant:
    """Simulated AWS Partner Central agent: a prepared reply or error."""

    def __init__(self, answer: Reply | Exception) -> None:
        self.answer = answer
        self.questions: list[str] = []

    async def ask(self, question: str) -> Reply:
        self.questions.append(question)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def assistant(answer: Reply | Exception) -> tuple[FakeAssistant, BetaAsyncFunctionTool[Any]]:
    fake = FakeAssistant(answer)
    (tool,) = assistant_tools(cast(Any, fake))
    return fake, tool


def test_pc_assistant_returns_the_answer_and_the_refused_writes() -> None:
    reply = Reply(
        session_id="session-1",
        status=Status.REQUIRES_APPROVAL,
        text="Je propose de mettre à jour O1.",
        tools=["get_full_opportunity", "update_opportunity_enhanced"],
        pending=[PendingWrite("t3", "update_opportunity_enhanced", {"opportunityId": "O1"})],
    )
    fake, tool = assistant(reply)
    assert tool.name == "pc_assistant"
    assert json.loads(call(tool, question="Mets à jour O1")) == {
        "status": "requires_approval",
        "answer": "Je propose de mettre à jour O1.",
        "tools": ["get_full_opportunity", "update_opportunity_enhanced"],
        "refused_writes": [
            {"tool": "update_opportunity_enhanced", "parameters": {"opportunityId": "O1"}}
        ],
    }
    assert fake.questions == ["Mets à jour O1"]


@pytest.mark.parametrize(
    "error", [MCPError(-32004, "Too many requests"), PartnerCentralAgentError("catalog inconnu")]
)
def test_pc_assistant_errors_become_tool_errors(error: Exception) -> None:
    _, tool = assistant(error)
    with pytest.raises(ToolError, match="agent Partner Central indisponible"):
        call(tool, question="Combien d'opportunités ?")


def test_ace_candidates_lists_aws_opportunities_not_yet_declared(table: "Table") -> None:
    boond_api = FakeBoond()
    boond_api.opportunity(2986, "Plateforme data sur AWS", "aws")
    boond_api.opportunity(2991, "Projet Azure seul", "azure")
    (tool,) = candidate_tools(boond_api, MappingStore(table))
    assert tool.name == "ace_candidates"
    assert json.loads(call(tool)) == [
        {
            "source": "boond#opportunity#2986",
            "title": "Plateforme data sur AWS",
            "pending_version": None,
            "prospect": None,
        }
    ]


def scoped(api: FakeBoond) -> Perimeter:
    """Opportunity 7 and company 70 in scope; opportunity 8 is not."""
    api.opportunities["7"] = {"title": "Dans le périmètre", "tools": ["aws"], "manager": 10}
    api.opportunities["8"] = {"title": "Hors périmètre", "tools": ["aws"], "manager": 11}
    api.company(70, name="Altiplano Énergie", manager=10)
    api.company(80, name="Société Hexagone", manager=11)
    return Perimeter(api, Scope(managers=(10,)))


def test_ace_candidates_leaves_out_what_is_not_in_scope(table: "Table") -> None:
    boond_api = FakeBoond()
    perimeter = scoped(boond_api)
    (tool,) = candidate_tools(boond_api, MappingStore(table), perimeter=perimeter)
    assert [found["source"] for found in json.loads(call(tool))] == ["boond#opportunity#7"]


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize(
    ("action", "source", "target"),
    [
        ("opportunity_to_ace", "boond#opportunity#8", "pc#opportunity#O1"),
        ("pipeline_update", "boond#opportunity#8", "pc#opportunity#O1"),
        ("account_mapping", "boond#company#80", "pc#account#acc-1"),
    ],
)
def test_nothing_is_proposed_out_of_scope(
    table: "Table", dry_run: bool, action: str, source: str, target: str
) -> None:
    boond_api = FakeBoond()
    proposals = proposals_for(table, dry_run=dry_run, boond_api=boond_api)
    proposals.perimeter = scoped(boond_api)
    propose = by_name(mapping_tools(proposals))["propose"]
    arguments = {"action": action, "source_version": "v1", "summary": SUMMARY}

    with pytest.raises(ToolError, match="hors du périmètre"):
        call(propose, source=source, match={"target": target}, **arguments)
    assert proposals.recorded == [] and boond_api.actions == {}

    inside = source.replace("#80", "#70").replace("#8", "#7")
    call(propose, source=inside, match={"target": target}, **arguments)
    assert [found["source"] for found in proposals.recorded] == [inside]


def test_an_unreadable_scope_proposes_nothing(table: "Table") -> None:
    boond_api = FakeBoond()
    proposals = proposals_for(table, dry_run=True, boond_api=boond_api)
    proposals.perimeter = scoped(boond_api)
    boond_api.errors["boond_opportunities_search"] = "BoondManager API 503"
    propose = by_name(mapping_tools(proposals))["propose"]
    with pytest.raises(ToolError, match="périmètre illisible"):
        call(
            propose,
            action="opportunity_to_ace",
            source="boond#opportunity#7",
            source_version="v1",
            summary=SUMMARY,
            match={"target": "pc#opportunity#O1"},
        )
    assert proposals.recorded == []


def test_ace_candidates_reports_a_boond_failure(table: "Table") -> None:
    boond_api = FakeBoond()
    boond_api.errors["boond_application_dictionary"] = "BoondManager API 503"
    (tool,) = candidate_tools(boond_api, MappingStore(table))
    with pytest.raises(ToolError, match="recherche Boond impossible"):
        call(tool)


ACE_FIELDS = {
    "industry": "Energy - Power and Utilities",
    "use_case": "AI Machine Learning and Analytics",
    "monthly_aws_spend": 8000,
}


def boond_with_opportunity(**changes: Any) -> FakeBoond:
    boond_api = FakeBoond()
    attributes = {
        "title": "Plateforme data sur AWS",
        "description": "Centraliser les données de production pour prévoir la demande.",
        "closingDate": "2030-03-15",
        **changes,
    }
    boond_api.opportunity_details(
        7,
        company={"name": "Altiplano Énergie", "website": "altiplano.example", "country": "France"},
        **attributes,
    )
    return boond_api


def ace_tool(proposals: Proposals) -> BetaAsyncFunctionTool[Any]:
    return by_name(mapping_tools(proposals))["propose_ace_opportunity"]


def test_a_new_ace_opportunity_is_proposed_with_its_full_draft(table: "Table") -> None:
    boond_api = boond_with_opportunity()
    proposals = proposals_for(table, dry_run=False, boond_api=boond_api)
    answer = call(
        ace_tool(proposals),
        source=OPPORTUNITY.key,
        source_version="2026-12-17",
        summary="Opportunité data AWS du jeu de démo.",
        ace={**ACE_FIELDS, "delivery_models": ["Professional Services", "Managed Services"]},
    )
    assert answer == "Proposition en attente de décision sur l'action Boond boond#action#100."
    stored = proposals.store.get(Subject(OPPORTUNITY, Action.OPPORTUNITY_TO_ACE))
    assert stored is not None and stored.ace is not None
    assert stored.ace["delivery_models"] == ["Professional Services", "Managed Services"]
    assert stored.ace["monthly_aws_spend"] == 8000
    text = boond_api.actions["100"]["arguments"]["text"]
    assert "Opportunité data AWS du jeu de démo.<br><br>Brouillon ACE (catalog Sandbox) :" in text
    assert "- Customer.Account.CompanyName : Altiplano Énergie" in text
    assert "- PartnerOpportunityIdentifier : AO7" in text


def test_a_dry_run_reads_boond_and_records_the_choices(table: "Table") -> None:
    proposals = proposals_for(table, dry_run=True, boond_api=boond_with_opportunity())
    answer = call(
        ace_tool(proposals),
        source=OPPORTUNITY.key,
        source_version="v1",
        summary=SUMMARY,
        ace=ACE_FIELDS,
    )
    assert "à blanc" in answer
    assert proposals.recorded[0]["ace"]["use_case"] == "AI Machine Learning and Analytics"
    assert proposals.store.get(Subject(OPPORTUNITY, Action.OPPORTUNITY_TO_ACE)) is None


def test_unknown_ace_values_come_back_with_the_allowed_ones(table: "Table") -> None:
    proposals = proposals_for(table, dry_run=False, boond_api=boond_with_opportunity())
    expected = r"cas d'usage inconnu.*cas d'usage possibles : .*Archiving"
    with pytest.raises(ToolError, match=expected):
        call(
            ace_tool(proposals),
            source=OPPORTUNITY.key,
            source_version="v1",
            summary=SUMMARY,
            ace={**ACE_FIELDS, "use_case": "Data"},
        )


def test_an_incomplete_boond_opportunity_is_not_proposed(table: "Table") -> None:
    boond_api = boond_with_opportunity(description="Court.", closingDate="2020-01-01")
    proposals = proposals_for(table, dry_run=False, boond_api=boond_api)
    with pytest.raises(ToolError, match=r"brouillon ACE incomplet.*description.*date de clôture"):
        call(
            ace_tool(proposals),
            source=OPPORTUNITY.key,
            source_version="v1",
            summary=SUMMARY,
            ace=ACE_FIELDS,
        )
    assert boond_api.actions == {}


@pytest.mark.parametrize(
    ("source", "boond_api", "message"),
    [
        ("boond#company#42", FakeBoond(), "source attendue : une opportunité Boond"),
        ("boond#opportunity#7", None, "Boond indisponible"),
        ("boond#opportunity#8", FakeBoond(), "lecture Boond impossible"),
    ],
)
def test_ace_draft_problems_are_reported_to_claude(
    table: "Table", source: str, boond_api: FakeBoond | None, message: str
) -> None:
    proposals = proposals_for(table, dry_run=False, boond_api=boond_api)
    with pytest.raises(ToolError, match=message):
        call(
            ace_tool(proposals), source=source, source_version="v1", summary=SUMMARY, ace=ACE_FIELDS
        )


def test_propose_only_links_an_existing_ace_opportunity(table: "Table") -> None:
    propose = by_name(mapping_tools(proposals_for(table, dry_run=True)))["propose"]
    with pytest.raises(ToolError, match="appelle propose_ace_opportunity"):
        call(
            propose,
            action="opportunity_to_ace",
            source=OPPORTUNITY.key,
            source_version="v1",
            summary=SUMMARY,
        )


def test_a_boond_lead_is_not_declared_in_ace(table: "Table") -> None:
    api = FakeBoond()
    api.open_opportunity(3000, "Piste AWS", "aws", company=7540, state=0)
    api.companies["7540"] = {"name": "Gypaète Logistique"}
    proposals = Proposals(MappingStore(table), dry_run=True, prospect_states=(0,))
    (tool,) = candidate_tools(api, proposals.store, prospect_states=(0,))
    assert json.loads(call(tool)) == []
    propose = next(t for t in mapping_tools(proposals) if t.name == "propose")
    arguments = {"source": "boond#opportunity#3000", "source_version": "v1", "summary": "Piste"}
    with pytest.raises(ToolError, match="sans toi"):
        call(propose, action="opportunity_to_lead", **arguments)


def test_an_opportunity_still_a_lead_gets_no_ace_draft(table: "Table") -> None:
    api = boond_with_opportunity()
    api.opportunities["7"]["state"] = 0
    proposals = proposals_for(table, dry_run=False, boond_api=api)
    proposals.prospect_states = (0,)
    with pytest.raises(ToolError, match="encore une piste"):
        call(
            ace_tool(proposals),
            source=OPPORTUNITY.key,
            source_version="2026-12-17",
            summary="Piste.",
            ace=ACE_FIELDS,
        )
    assert api.actions == {}
