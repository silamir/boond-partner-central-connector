import asyncio
import dataclasses
import json
from datetime import date
from typing import TYPE_CHECKING, Any, cast

import pytest
from boond_fakes import FakeBoond
from botocore.exceptions import ClientError
from pc_fakes import agent_over, answered, use

from boond_partner_central.ace_draft import AceChoices
from boond_partner_central.ace_write import (
    SUBMISSION,
    AceWrites,
    find_in_ace,
    follow_ups,
    instruction,
    report_in_boond,
    request_ace_writes,
    targets,
)
from boond_partner_central.agent.partner_central_agent import Reply, Status
from boond_partner_central.confirmation import EXPIRED, Relay
from boond_partner_central.mappings import (
    Action,
    MappingStore,
    Proposal,
    State,
    Subject,
    boond,
    partner_central,
)
from boond_partner_central.review_queue import BoondReviewQueue

if TYPE_CHECKING:
    from types_boto3_dynamodb.service_resource import Table

TODAY = date(2026, 12, 17)
OPPORTUNITY = boond("opportunity", 7)
TO_ACE = Subject(OPPORTUNITY, Action.OPPORTUNITY_TO_ACE)
ACE = partner_central("opportunity", "O1234567")
VALIDATOR = boond("resource", 1)
CHOICES = AceChoices("Energy - Power and Utilities", "AI Machine Learning and Analytics", 8000)


def run(coroutine: Any) -> Any:
    return asyncio.run(coroutine)


class FakeAceReader:
    """Partner Central reads: opportunities by ID, and the recent list."""

    def __init__(self, *opportunities: dict[str, Any], broken: str | None = None) -> None:
        self.opportunities = {o["Id"]: o for o in opportunities}
        self.broken = broken
        self.calls: list[tuple[str, Any]] = []

    def get_opportunity(self, identifier: str) -> dict[str, Any]:
        self.calls.append(("get_opportunity", identifier))
        if identifier == self.broken or identifier not in self.opportunities:
            raise ClientError({"Error": {"Code": "ResourceNotFoundException"}}, "GetOpportunity")
        return self.opportunities[identifier]

    def list_opportunities(
        self, stages: list[str] | None = None, limit: int | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append(("list_opportunities", limit))
        return list(self.opportunities.values())


def in_ace(identifier: str, ident: str = ACE.id, review: str = "Submitted") -> dict[str, Any]:
    return {
        "Id": ident,
        "PartnerOpportunityIdentifier": identifier,
        "LifeCycle": {"ReviewStatus": review},
    }


@pytest.fixture
def boond_api() -> FakeBoond:
    boond_api = FakeBoond()
    boond_api.opportunity_details(
        7,
        company={"name": "Altiplano Énergie", "website": "altiplano.example", "country": "France"},
        title="Plateforme data sur AWS",
        description="Centraliser les données de production pour prévoir la demande.",
        closingDate="2030-03-15",
    )
    return boond_api


@pytest.fixture
def store(table: "Table") -> MappingStore:
    return MappingStore(table)


def validated(
    store: MappingStore,
    subject: Subject = TO_ACE,
    target: Any = None,
    ace: dict[str, Any] | None = None,
) -> Proposal:
    store.propose(subject, "v1", target=target, ace=ace)
    store.validate(subject, "v1", "boond:action:50")
    proposal = store.get(subject)
    assert proposal is not None
    return proposal


def creation_requested() -> Any:
    request = {
        "tool_use_id": "tooluse_c1",
        "tool_name": "opportunity_creator",
        "input": {"payload": {"PartnerOpportunityIdentifier": "AO7"}},
    }
    return answered(
        use("tooluse_c1", "thinking"),
        {"type": "tool_approval_request", "content": {"text": json.dumps(request)}},
        status="requires_approval",
    )


def writes(
    store: MappingStore, boond_api: FakeBoond, reader: FakeAceReader, *answers: Any
) -> tuple[AceWrites, Any]:
    pc, client = agent_over(*answers)
    relay = Relay(store, BoondReviewQueue(boond_api), pc, VALIDATOR)
    return run(request_ace_writes(relay, reader, "Sandbox", TODAY)), client  # type: ignore[arg-type]


def test_a_new_opportunity_is_asked_to_partner_central_exactly_as_drafted(
    store: MappingStore, boond_api: FakeBoond
) -> None:
    validated(store, ace=CHOICES.as_item())

    done, client = writes(store, boond_api, FakeAceReader(), creation_requested())

    assert done.requested == ["boond#opportunity#7 opportunity_to_ace v1"]
    (message,) = client.sent()
    sent = message["content"][0]["text"]
    assert sent.startswith("Dans le catalog Sandbox, crée une nouvelle opportunité")
    assert "vérification des brouillons existants" in sent
    assert "Ne la soumets pas encore" in sent
    payload = json.loads(sent.split("\n\n", 1)[1])
    assert payload["PartnerOpportunityIdentifier"] == "AO7"
    assert "Catalog" not in payload
    proposal = store.get(TO_ACE)
    assert proposal is not None and proposal.state is State.CONFIRMING
    text = boond_api.actions["100"]["arguments"]["text"]
    assert "Écarts avec le brouillon validé (validation n° 1) :" in text
    assert "Écriture Partner Central : opportunity_creator" in text


def test_a_validated_link_is_written_without_asking_partner_central(
    store: MappingStore, boond_api: FakeBoond
) -> None:
    validated(store, target=ACE)
    done, client = writes(store, boond_api, FakeAceReader())
    assert done.linked == ["boond#opportunity#7 opportunity_to_ace v1"]
    assert client.sent() == []
    linked = store.get(TO_ACE)
    assert linked is not None and linked.state is State.WRITTEN and linked.target == ACE


def test_an_opportunity_already_in_ace_with_the_boond_id_is_never_created_again(
    store: MappingStore, boond_api: FakeBoond
) -> None:
    validated(store, ace=CHOICES.as_item())
    done, client = writes(store, boond_api, FakeAceReader(in_ace("AO7")))
    assert done.linked == ["boond#opportunity#7 opportunity_to_ace v1"]
    assert client.sent() == []
    linked = store.get(TO_ACE)
    assert linked is not None and linked.target == ACE


@pytest.mark.parametrize(
    ("ace", "closing", "code"),
    [
        (None, "2030-03-15", "ace_choices_missing"),
        (CHOICES.as_item(), "2026-11-30", "draft_incomplete"),
    ],
)
def test_a_draft_that_cannot_be_rebuilt_is_put_in_error(
    store: MappingStore,
    boond_api: FakeBoond,
    ace: dict[str, Any] | None,
    closing: str,
    code: str,
) -> None:
    boond_api.opportunities["7"]["closingDate"] = closing
    validated(store, ace=ace)
    done, client = writes(store, boond_api, FakeAceReader())
    assert done.failed == ["boond#opportunity#7 opportunity_to_ace v1"]
    assert client.sent() == []
    failed = store.get(TO_ACE)
    assert failed is not None and failed.state is State.ERROR and failed.error_code == code


def test_partner_central_preparing_no_write_is_a_failure(
    store: MappingStore, boond_api: FakeBoond
) -> None:
    validated(store, ace=CHOICES.as_item())
    done, _ = writes(store, boond_api, FakeAceReader(), answered(), answered())
    assert done.failed == ["boond#opportunity#7 opportunity_to_ace v1"]


def test_an_unreadable_boond_opportunity_is_retried_next_run(
    store: MappingStore, boond_api: FakeBoond
) -> None:
    boond_api.errors["boond_opportunities_information"] = "503 Boond indisponible"
    validated(store, ace=CHOICES.as_item())
    done, _ = writes(store, boond_api, FakeAceReader())
    assert done.retry == ["boond#opportunity#7 opportunity_to_ace v1"]
    waiting = store.get(TO_ACE)
    assert waiting is not None and waiting.state is State.VALIDATED


def test_a_declaration_whose_confirmation_expired_is_requested_again(
    store: MappingStore, boond_api: FakeBoond
) -> None:
    validated(store, ace=CHOICES.as_item())
    store.mark_error(TO_ACE, "v1", EXPIRED)

    done, client = writes(store, boond_api, FakeAceReader(), creation_requested())

    assert done.requested == ["boond#opportunity#7 opportunity_to_ace v1"]
    assert len(client.sent()) == 1
    proposal = store.get(TO_ACE)
    assert proposal is not None
    assert (proposal.state, proposal.error_code) == (State.CONFIRMING, None)


def test_an_expired_declaration_found_in_ace_meanwhile_is_linked(
    store: MappingStore, boond_api: FakeBoond
) -> None:
    validated(store, ace=CHOICES.as_item())
    store.mark_error(TO_ACE, "v1", EXPIRED)

    done, client = writes(store, boond_api, FakeAceReader(in_ace("AO7")))

    assert done.linked == ["boond#opportunity#7 opportunity_to_ace v1"]
    assert client.sent() == []
    linked = store.get(TO_ACE)
    assert linked is not None and linked.state is State.WRITTEN and linked.target == ACE


@pytest.mark.parametrize("code", ["pc_error", "draft_incomplete", "confirmation_failed"])
def test_a_declaration_in_another_error_is_not_retried(
    store: MappingStore, boond_api: FakeBoond, code: str
) -> None:
    validated(store, ace=CHOICES.as_item())
    store.mark_error(TO_ACE, "v1", code)
    assert writes(store, boond_api, FakeAceReader())[0] == AceWrites()


def test_other_validated_proposals_are_left_to_their_own_flow(
    store: MappingStore, boond_api: FakeBoond
) -> None:
    validated(store, Subject(ACE, Action.PIPELINE_UPDATE), target=OPPORTUNITY)
    assert writes(store, boond_api, FakeAceReader())[0] == AceWrites()


def test_the_created_opportunity_is_found_by_its_boond_id() -> None:
    reader = FakeAceReader(in_ace("AO8", "O1111111"), in_ace("AO7"), broken="O2222222")
    reply = "Opportunités O2222222 et O1111111 vues ; O1234567 créée."
    assert find_in_ace(reader, "AO7", reply) == ACE  # type: ignore[arg-type]
    assert ("list_opportunities", 200) not in reader.calls
    assert find_in_ace(reader, "AO7") == ACE  # type: ignore[arg-type]
    assert find_in_ace(reader, "AO9", "O1234567") is None  # type: ignore[arg-type]


def test_targets_look_up_creations_and_keep_known_targets(store: MappingStore) -> None:
    target_of = targets(FakeAceReader(in_ace("AO7")))  # type: ignore[arg-type]
    reply = Reply("s", Status.COMPLETE, "Créée.", [], [])
    assert target_of(validated(store, ace=CHOICES.as_item()), reply) == ACE
    link = validated(store, Subject(boond("opportunity", 8), Action.OPPORTUNITY_TO_ACE), ACE)
    assert target_of(link, reply) == ACE


@pytest.mark.parametrize(
    ("target", "reader", "how", "review"),
    [
        (None, FakeAceReader(in_ace("AO7")), "Créée par l'agent", "Submitted"),
        (ACE, FakeAceReader(in_ace("AO7")), "Rapprochée", "Submitted"),
        (None, FakeAceReader(), "Créée par l'agent", "illisible"),
    ],
)
def test_the_ace_opportunity_is_reported_on_the_boond_opportunity(
    store: MappingStore,
    boond_api: FakeBoond,
    target: Any,
    reader: FakeAceReader,
    how: str,
    review: str,
) -> None:
    proposal = validated(store, target=target)
    report = report_in_boond(BoondReviewQueue(boond_api), reader, "Sandbox", VALIDATOR)  # type: ignore[arg-type]
    run(report(proposal, ACE))
    (action,) = boond_api.actions.values()
    assert action["flags"] == set()
    assert action["arguments"]["opportunityId"] == "7"
    text = action["arguments"]["text"]
    assert text.startswith("Co-sell AWS · opportunité ACE O1234567<br>")
    assert "liée à l'opportunité ACE O1234567 (catalog Sandbox, identifiant partenaire AO7)" in text
    assert how in text and f"Statut de revue AWS : {review}." in text


def test_the_ace_report_names_the_prospect_it_follows(
    store: MappingStore, boond_api: FakeBoond
) -> None:
    lead = Subject(OPPORTUNITY, Action.OPPORTUNITY_TO_LEAD)
    store.propose(lead, "v1")
    store.validate(lead, "v1", "policy:test")
    store.mark_written(lead, "v1", partner_central("lead", "eng-1"))
    reader: Any = FakeAceReader(in_ace("AO7"))
    report = report_in_boond(BoondReviewQueue(boond_api), reader, "Sandbox", None, store)
    run(report(validated(store), ACE))
    (action,) = boond_api.actions.values()
    assert "suite au prospect Partner Central eng-1" in action["arguments"]["text"]


def test_only_ace_writes_are_reported(store: MappingStore, boond_api: FakeBoond) -> None:
    company = boond("company", 7540)
    proposal = validated(store, Subject(company, Action.ACCOUNT_MAPPING), target=ACE)
    report = report_in_boond(BoondReviewQueue(boond_api), FakeAceReader(), "Sandbox", None)  # type: ignore[arg-type]
    run(report(proposal, OPPORTUNITY))
    assert boond_api.actions == {}


@pytest.mark.parametrize(
    ("review", "expected"),
    [
        ("Pending Submission", SUBMISSION.format(catalog="Sandbox", identifier=ACE.id)),
        ("Submitted", None),
        (None, None),
    ],
)
def test_a_created_opportunity_still_pending_submission_is_submitted_next(
    store: MappingStore, review: str | None, expected: str | None
) -> None:
    proposal = validated(store)
    reader = FakeAceReader(in_ace("AO7", review=review) if review else {"Id": ACE.id})
    assert follow_ups(cast(Any, reader), "Sandbox")(proposal, ACE) == expected


def test_no_submission_is_asked_for_an_unreadable_or_linked_opportunity(
    store: MappingStore,
) -> None:
    unreadable = FakeAceReader(broken=ACE.id)
    assert follow_ups(cast(Any, unreadable), "Sandbox")(validated(store), ACE) is None
    update = Subject(ACE, Action.PIPELINE_UPDATE)
    store.propose(update, "v1", target=OPPORTUNITY)
    store.validate(update, "v1", "boond:action:50")
    pipeline = store.get(update)
    assert pipeline is not None
    reader = FakeAceReader(in_ace("AO7", review="Pending Submission"))
    assert follow_ups(cast(Any, reader), "Sandbox")(pipeline, ACE) is None


def test_the_instruction_carries_the_draft_without_its_catalog() -> None:
    from boond_partner_central.ace_draft import AceDraft, BoondFacts, Customer

    facts = BoondFacts(
        OPPORTUNITY,
        "Titre",
        "Une description assez longue.",
        "2030-01-01",
        Customer("A", "a.example", "", "", "FR"),
    )
    text = instruction(AceDraft(facts, CHOICES, "Sandbox"))
    assert "demande l'approbation de la création" in text
    assert json.loads(text.split("\n\n", 1)[1])["Project"]["Title"] == "Titre"


def test_a_proposal_changed_since_reading_waits_for_the_next_run(
    store: MappingStore, boond_api: FakeBoond, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale = dataclasses.replace(validated(store, target=ACE), version="v0")
    monkeypatch.setattr(store, "in_state", lambda state: iter([stale]))
    done, _ = writes(store, boond_api, FakeAceReader())
    assert done == AceWrites()
    current = store.get(TO_ACE)
    assert current is not None and current.state is State.VALIDATED
