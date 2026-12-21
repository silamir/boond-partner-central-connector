import asyncio
from typing import TYPE_CHECKING, Any

import pytest
from boond_fakes import FakeBoond, result

from boond_partner_central import ace_candidates as module
from boond_partner_central.ace_candidates import (
    BoondSearchError,
    Candidate,
    ace_candidates,
    aws_opportunities,
    aws_tool_ids,
    is_aws_tool,
    undeclared,
)
from boond_partner_central.mappings import (
    Action,
    Confirmation,
    MappingStore,
    State,
    Subject,
    boond,
    partner_central,
)

if TYPE_CHECKING:
    from types_boto3_dynamodb.service_resource import Table


def run(coroutine: Any) -> Any:
    return asyncio.run(coroutine)


@pytest.fixture
def boond_api() -> FakeBoond:
    return FakeBoond()


@pytest.fixture
def store(table: "Table") -> MappingStore:
    return MappingStore(table)


def test_an_opportunity_with_the_aws_tool_is_detected_and_one_without_is_not(
    boond_api: FakeBoond,
) -> None:
    data = boond_api.opportunity(2986, "Plateforme data sur AWS", "aws")
    both = boond_api.opportunity(2990, "Migration multi-cloud", "azure", "aws")
    boond_api.opportunity(2991, "Projet Azure seul", "azure")
    boond_api.opportunity(2992, "Sans outil")

    found = run(aws_opportunities(boond_api))

    assert found == [
        Candidate(both, "Migration multi-cloud"),
        Candidate(data, "Plateforme data sur AWS"),
    ]
    assert boond_api.calls[-1] == (
        "boond_opportunities_search",
        {"tools": ["aws"], "page": 1, "pageSize": 500},
    )


@pytest.mark.parametrize(
    ("entry", "aws"),
    [
        ({"id": "aws", "value": "AWS"}, True),
        ({"id": 42, "value": " Aws "}, True),
        ({"id": "AWS", "value": "Amazon"}, True),
        ({"id": "awscli", "value": "AWS CLI"}, False),
        ({"id": "azure", "value": "Azure"}, False),
        ({"value": "aws"}, True),
    ],
)
def test_the_aws_tool_is_matched_without_case(entry: dict[str, Any], aws: bool) -> None:
    assert is_aws_tool(entry) is aws


def test_the_aws_tool_comes_from_the_dictionary(boond_api: FakeBoond) -> None:
    boond_api.tools.append({"id": 7, "isEnabled": True, "value": "aws"})
    assert run(aws_tool_ids(boond_api)) == ["aws", "7"]


@pytest.mark.parametrize(
    ("tools", "message"),
    [
        ([{"id": "azure", "value": "Azure"}], "absent du dictionnaire"),
        ("pas du json", "illisible"),
    ],
)
def test_without_an_aws_tool_the_search_stops(
    boond_api: FakeBoond, tools: Any, message: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if isinstance(tools, str):
        monkeypatch.setattr(
            boond_api, "_boond_application_dictionary", lambda arguments: result(tools)
        )
    else:
        boond_api.tools = tools
    with pytest.raises(BoondSearchError, match=message):
        run(aws_tool_ids(boond_api))


def test_a_gateway_refusal_is_reported(boond_api: FakeBoond) -> None:
    boond_api.errors["boond_opportunities_search"] = "ValidationException - invalid"
    with pytest.raises(BoondSearchError, match="boond_opportunities_search : ValidationException"):
        run(aws_opportunities(boond_api))
    boond_api.errors["boond_application_dictionary"] = ""
    with pytest.raises(BoondSearchError, match="sans message"):
        run(aws_opportunities(boond_api))


def test_no_aws_opportunity_gives_an_empty_list(boond_api: FakeBoond) -> None:
    boond_api.opportunity(2991, "Projet Azure seul", "azure")
    assert run(aws_opportunities(boond_api)) == []


def test_every_page_is_read(boond_api: FakeBoond, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "PAGE_SIZE", 2)
    for ident in range(3001, 3006):
        boond_api.opportunity(ident, f"Opportunité {ident}", "aws")
    found = run(aws_opportunities(boond_api))
    assert len(found) == 5
    assert [arguments["page"] for _, arguments in boond_api.calls[1:]] == [1, 2, 3]


def test_pagination_stops_at_the_server_cap(
    boond_api: FakeBoond, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "PAGE_SIZE", 1)
    monkeypatch.setattr(module, "MAX_PAGES", 2)
    for ident in range(3001, 3005):
        boond_api.opportunity(ident, f"Opportunité {ident}", "aws")
    assert len(run(aws_opportunities(boond_api))) == 2


def test_already_declared_opportunities_are_left_out(
    boond_api: FakeBoond, store: MappingStore
) -> None:
    new = boond_api.opportunity(3001, "Nouvelle", "aws")
    pending = boond_api.opportunity(3002, "En attente du commercial", "aws")
    validated = boond_api.opportunity(3003, "Validée", "aws")
    refused = boond_api.opportunity(3004, "Refusée", "aws")
    linked = boond_api.opportunity(3005, "Déjà liée", "aws")

    store.propose(Subject(pending, Action.OPPORTUNITY_TO_ACE), "v1")
    store.propose(Subject(validated, Action.OPPORTUNITY_TO_ACE), "v1")
    store.validate(Subject(validated, Action.OPPORTUNITY_TO_ACE), "v1", "boond:action:1")
    store.propose(Subject(refused, Action.OPPORTUNITY_TO_ACE), "v1")
    store.refuse(Subject(refused, Action.OPPORTUNITY_TO_ACE), "v1", "boond:action:2")
    declared = Subject(linked, Action.OPPORTUNITY_TO_ACE)
    store.propose(declared, "v1")
    store.validate(declared, "v1", "boond:action:3")
    store.mark_written(declared, "v1", partner_central("opportunity", "O9"))

    found = run(ace_candidates(boond_api, store))

    assert found == [
        Candidate(pending, "En attente du commercial", pending_version="v1"),
        Candidate(new, "Nouvelle"),
    ]


def test_a_link_from_another_action_also_counts(boond_api: FakeBoond, store: MappingStore) -> None:
    opportunity = boond_api.opportunity(3001, "Rapprochée", "aws")
    match = Subject(partner_central("opportunity", "O9"), Action.PIPELINE_UPDATE)
    store.propose(match, "v1", target=opportunity)
    store.validate(match, "v1", "boond:action:1")
    store.mark_written(match, "v1", opportunity)
    assert run(ace_candidates(boond_api, store)) == []


def test_the_account_map_keeps_a_declaration_in_progress(store: MappingStore) -> None:
    """Validated or awaiting confirmation: still to declare on the map, never proposed again."""
    proposed, validated, confirming, refused, failed = (
        boond("opportunity", ident) for ident in (3001, 3002, 3003, 3004, 3005)
    )
    for opportunity in (proposed, validated, confirming, refused, failed):
        store.propose(Subject(opportunity, Action.OPPORTUNITY_TO_ACE), "v1")
    for opportunity in (validated, confirming, failed):
        store.validate(Subject(opportunity, Action.OPPORTUNITY_TO_ACE), "v1", "boond:action:1")
    store.await_confirmation(
        Subject(confirming, Action.OPPORTUNITY_TO_ACE),
        "v1",
        Confirmation(boond("action", 60), "session-1", ("tooluse_1",), "2026-12-21T10:00:00Z"),
    )
    store.refuse(Subject(refused, Action.OPPORTUNITY_TO_ACE), "v1", "boond:action:2")
    store.mark_error(Subject(failed, Action.OPPORTUNITY_TO_ACE), "v1", "pc_error")
    candidates = [
        Candidate(opportunity, str(opportunity.id))
        for opportunity in (proposed, validated, confirming, refused, failed)
    ]

    assert undeclared(store, candidates) == [Candidate(proposed, "3001", pending_version="v1")]
    assert undeclared(store, candidates, in_progress=True) == [
        Candidate(proposed, "3001", pending_version="v1"),
        Candidate(validated, "3002", in_progress=State.VALIDATED),
        Candidate(confirming, "3003", in_progress=State.CONFIRMING),
    ]
