import dataclasses
from typing import TYPE_CHECKING, Any

import pytest
from botocore.exceptions import ClientError

from boond_partner_central import mappings
from boond_partner_central.mappings import (
    Action,
    Confirmation,
    MappingStore,
    State,
    Subject,
    TransitionRefused,
    boond,
    partner_central,
)

if TYPE_CHECKING:
    from types_boto3_dynamodb.service_resource import Table

LEAD = partner_central("lead", "eng-1")
COMPANY = boond("company", 42)
OPPORTUNITY = boond("opportunity", 7)
ACE = partner_central("opportunity", "O123")
LEAD_IN = Subject(LEAD, Action.LEAD_TO_BOOND)
TO_ACE = Subject(OPPORTUNITY, Action.OPPORTUNITY_TO_ACE)


class Clock:
    def __init__(self) -> None:
        self.tick = 0

    def __call__(self) -> str:
        self.tick += 1
        return f"2026-12-17T10:00:{self.tick:02d}+00:00"


@pytest.fixture
def store(table: "Table") -> MappingStore:
    return MappingStore(table, clock=Clock())


def test_ref_keys_round_trip_and_reject_unknown_kinds() -> None:
    assert COMPANY.key == "boond#company#42"
    assert mappings.Ref.parse(LEAD.key) == LEAD
    with pytest.raises(ValueError, match="type d'objet"):
        boond("lead", 1)
    with pytest.raises(ValueError, match="identifiant"):
        partner_central("lead", "a#b")


def test_proposal_is_created_once_per_version(store: MappingStore) -> None:
    assert store.propose(LEAD_IN, "v1", score=0.87654, target=COMPANY)
    assert not store.propose(LEAD_IN, "v1", score=0.5)

    proposal = store.get(LEAD_IN)
    assert proposal is not None
    assert (proposal.state, proposal.version, proposal.score) == (State.PROPOSED, "v1", 0.877)
    assert proposal.target == COMPANY
    assert proposal.proposed_by == mappings.AGENT
    assert proposal.subject == LEAD_IN


def test_new_version_replaces_a_pending_proposal_but_keeps_its_creation_date(
    store: MappingStore,
) -> None:
    store.propose(LEAD_IN, "v1", score=0.9, target=COMPANY)
    first = store.get(LEAD_IN)

    assert store.propose(LEAD_IN, "v2")

    renewed = store.get(LEAD_IN)
    assert first is not None and renewed is not None
    assert (renewed.version, renewed.score, renewed.target) == ("v2", None, None)
    assert renewed.created_at == first.created_at
    assert renewed.updated_at > first.updated_at


def test_validated_proposal_is_not_replaced_before_it_is_written(store: MappingStore) -> None:
    store.propose(TO_ACE, "v1")
    store.validate(TO_ACE, "v1", "1234")

    assert not store.propose(TO_ACE, "v2")
    proposal = store.get(TO_ACE)
    assert proposal is not None
    assert (proposal.state, proposal.version, proposal.updated_by) == (
        State.VALIDATED,
        "v1",
        "1234",
    )


def test_decision_applies_only_to_the_version_shown(store: MappingStore) -> None:
    store.propose(LEAD_IN, "v1")
    store.propose(LEAD_IN, "v2")

    with pytest.raises(TransitionRefused):
        store.validate(LEAD_IN, "v1", "1234")


def test_refused_proposal_cannot_be_written(store: MappingStore) -> None:
    store.propose(TO_ACE, "v1")
    store.refuse(TO_ACE, "v1", "1234")

    with pytest.raises(TransitionRefused):
        store.mark_written(TO_ACE, "v1", ACE)
    assert store.links_of(OPPORTUNITY) == []


def test_written_proposal_records_the_link_in_both_directions(store: MappingStore) -> None:
    store.propose(TO_ACE, "v1", score=1.0)
    store.validate(TO_ACE, "v1", "1234")
    store.mark_written(TO_ACE, "v1", ACE)

    proposal = store.get(TO_ACE)
    assert proposal is not None
    assert (proposal.state, proposal.target) == (State.WRITTEN, ACE)
    [link] = store.links_of(OPPORTUNITY)
    assert (link.boond, link.partner_central, link.score) == (OPPORTUNITY, ACE, 1.0)
    assert store.links_of(ACE) == [link]


def test_link_is_keyed_boond_first_when_the_source_is_partner_central(
    store: MappingStore,
) -> None:
    store.propose(LEAD_IN, "v1")
    store.validate(LEAD_IN, "v1", "1234")
    store.mark_written(LEAD_IN, "v1", COMPANY)

    [link] = store.links_of(COMPANY)
    assert (link.boond, link.partner_central) == (COMPANY, LEAD)
    with pytest.raises(ValueError, match="autre système"):
        store.mark_written(LEAD_IN, "v1", partner_central("account", "a"))


def test_error_keeps_a_short_code_and_can_be_retried(store: MappingStore) -> None:
    store.propose(TO_ACE, "v1")
    store.validate(TO_ACE, "v1", "1234")
    with pytest.raises(ValueError, match="code d'erreur"):
        store.mark_error(TO_ACE, "v1", "Société X refusée")
    store.mark_error(TO_ACE, "v1", "ValidationException")

    proposal = store.get(TO_ACE)
    assert proposal is not None
    assert (proposal.state, proposal.error_code) == (State.ERROR, "ValidationException")

    store.mark_written(TO_ACE, "v1", ACE)
    written = store.get(TO_ACE)
    assert written is not None
    assert (written.state, written.error_code) == (State.WRITTEN, None)


def test_pending_proposals_are_listed_by_state_oldest_first(store: MappingStore) -> None:
    store.propose(LEAD_IN, "v1")
    store.propose(Subject(COMPANY, Action.ACCOUNT_MAPPING), "v1", score=0.7)
    store.propose(TO_ACE, "v1")
    store.refuse(TO_ACE, "v1", "1234")

    assert [p.source for p in store.in_state(State.PROPOSED)] == [LEAD, COMPANY]
    assert [p.source for p in store.in_state(State.REFUSED)] == [OPPORTUNITY]


def test_invalid_inputs_are_rejected(store: MappingStore) -> None:
    with pytest.raises(ValueError, match="score"):
        store.propose(LEAD_IN, "v1", score=1.5)
    store.propose(LEAD_IN, "v1")
    with pytest.raises(ValueError, match="auteur"):
        store.validate(LEAD_IN, "v1", "Jean Dupont")
    with pytest.raises(TransitionRefused):
        store.mark_written(LEAD_IN, "v9", COMPANY)


def test_every_transition_target_is_a_known_state() -> None:
    assert set(mappings.TRANSITIONS) == set(State)
    for targets in mappings.TRANSITIONS.values():
        assert targets <= set(State)


def test_default_clock_writes_utc_timestamps(table: "Table") -> None:
    MappingStore(table).propose(LEAD_IN, "v1")

    proposal = MappingStore(table).get(LEAD_IN)
    assert proposal is not None
    assert proposal.created_at.endswith("+00:00")


def test_listing_by_state_follows_pagination(
    table: "Table", store: MappingStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(3):
        store.propose(Subject(boond("company", i), Action.ACCOUNT_MAPPING), "v1")
    query = table.query
    monkeypatch.setattr(table, "query", lambda **kwargs: query(Limit=1, **kwargs))

    assert len(list(store.in_state(State.PROPOSED))) == 3


def test_other_dynamodb_errors_are_not_hidden(table: "Table", store: MappingStore) -> None:
    table.delete()
    with pytest.raises(ClientError, match="ResourceNotFound"):
        store.propose(LEAD_IN, "v1")
    with pytest.raises(ClientError, match="ResourceNotFound"):
        store.validate(LEAD_IN, "v1", "1234")
    with pytest.raises(ClientError, match="ResourceNotFound"):
        store.attach_review(LEAD_IN, "v1", boond("action", 1))


def test_transaction_errors_other_than_conditions_are_not_hidden(
    table: "Table", store: MappingStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.propose(LEAD_IN, "v1")
    store.validate(LEAD_IN, "v1", "1234")

    def throttled(**_: object) -> None:
        raise ClientError({"Error": {"Code": "ThrottlingException"}}, "TransactWriteItems")

    monkeypatch.setattr(table.meta.client, "transact_write_items", throttled)
    with pytest.raises(ClientError, match="Throttling"):
        store.mark_written(LEAD_IN, "v1", COMPANY)


def test_validation_actions_contacts_and_resources_are_boond_refs() -> None:
    for kind in ("contact", "resource", "action"):
        assert mappings.Ref.parse(f"boond#{kind}#9") == boond(kind, 9)


def test_review_action_is_attached_once_and_dropped_by_a_new_version(
    store: MappingStore,
) -> None:
    store.propose(TO_ACE, "v1")
    store.attach_review(TO_ACE, "v1", boond("action", 31))
    with pytest.raises(TransitionRefused, match="déjà notée"):
        store.attach_review(TO_ACE, "v1", boond("action", 32))
    with pytest.raises(ValueError, match="action Boond"):
        store.attach_review(TO_ACE, "v1", OPPORTUNITY)
    first = store.get(TO_ACE)
    assert first is not None and first.review == boond("action", 31)

    store.propose(TO_ACE, "v2")
    renewed = store.get(TO_ACE)
    assert renewed is not None and renewed.review is None
    with pytest.raises(TransitionRefused):
        store.attach_review(TO_ACE, "v1", boond("action", 33))


def test_review_needs_a_pending_proposal(store: MappingStore) -> None:
    store.propose(TO_ACE, "v1")
    store.refuse(TO_ACE, "v1", "boond:action:31")
    with pytest.raises(TransitionRefused):
        store.attach_review(TO_ACE, "v1", boond("action", 31))


@pytest.mark.parametrize("decide", ["refuse", "written"])
def test_a_decided_object_is_not_proposed_again(store: MappingStore, decide: str) -> None:
    store.propose(TO_ACE, "v1")
    if decide == "refuse":
        store.refuse(TO_ACE, "v1", "boond:action:31")
    else:
        store.validate(TO_ACE, "v1", "boond:action:31")
        store.mark_written(TO_ACE, "v1", ACE)

    assert not store.propose(TO_ACE, "v2")
    proposal = store.get(TO_ACE)
    assert proposal is not None and proposal.version == "v1"


def test_a_pipeline_update_is_renewed_after_a_decision(store: MappingStore) -> None:
    update = Subject(OPPORTUNITY, Action.PIPELINE_UPDATE)
    store.propose(update, "v1")
    store.refuse(update, "v1", "boond:action:31")
    assert store.propose(update, "v2")
    store.validate(update, "v2", "boond:action:32")
    assert not store.propose(update, "v3")


SESSION = "session-550e8400-e29b-41d4-a716-446655440000"


def confirmation(action: int = 60, *tool_use_ids: str) -> Confirmation:
    return Confirmation(
        boond("action", action),
        SESSION,
        tool_use_ids or ("tooluse_1",),
        "2026-12-17T12:00:00+00:00",
    )


@pytest.mark.parametrize(
    ("action", "session", "tool_use_ids", "message"),
    [
        (boond("opportunity", 7), SESSION, ("t1",), "action Boond"),
        (boond("action", 60), "conversation-1", ("t1",), "session Partner Central"),
        (boond("action", 60), SESSION, (), "appels d'outil"),
        (boond("action", 60), SESSION, ("t 1",), "appels d'outil"),
    ],
)
def test_a_confirmation_keeps_only_valid_ids(
    action: Any, session: str, tool_use_ids: tuple[str, ...], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        Confirmation(action, session, tool_use_ids, "2026-12-17T12:00:00+00:00")


def test_a_validated_proposal_awaits_confirmation_then_is_written(store: MappingStore) -> None:
    store.propose(TO_ACE, "v1")
    store.validate(TO_ACE, "v1", "boond:action:50")
    store.await_confirmation(TO_ACE, "v1", confirmation(60, "a", "b"))
    waiting = store.get(TO_ACE)
    assert waiting is not None and waiting.state is State.CONFIRMING
    assert waiting.confirmation == confirmation(60, "a", "b")
    assert [p.subject for p in store.in_state(State.CONFIRMING)] == [TO_ACE]

    store.await_confirmation(TO_ACE, "v1", confirmation(61))  # another write to confirm
    store.mark_written(TO_ACE, "v1", ACE)
    written = store.get(TO_ACE)
    assert written is not None and written.state is State.WRITTEN
    assert written.confirmation == confirmation(61)


def test_a_confirmation_remembers_what_the_previous_step_created(store: MappingStore) -> None:
    store.propose(TO_ACE, "v1")
    store.validate(TO_ACE, "v1", "boond:action:50")
    following = dataclasses.replace(confirmation(61), created=ACE)
    store.await_confirmation(TO_ACE, "v1", following)
    waiting = store.get(TO_ACE)
    assert waiting is not None and waiting.confirmation == following

    store.await_confirmation(TO_ACE, "v1", confirmation(62))  # no created object: forgotten
    again = store.get(TO_ACE)
    assert again is not None and again.confirmation is not None
    assert again.confirmation.created is None


def test_only_a_validated_proposal_awaits_confirmation(store: MappingStore) -> None:
    store.propose(TO_ACE, "v1")
    with pytest.raises(TransitionRefused):
        store.await_confirmation(TO_ACE, "v1", confirmation())


def test_a_written_fix_keeps_the_link_of_its_pair(store: MappingStore) -> None:
    store.propose(TO_ACE, "v1", score=0.95, target=ACE)
    store.validate(TO_ACE, "v1", "boond:action:50")
    store.mark_written(TO_ACE, "v1", ACE)
    (before,) = store.links_of(OPPORTUNITY)

    fix = Subject(OPPORTUNITY, Action.PIPELINE_UPDATE)
    store.propose(fix, "v1", target=ACE)
    store.validate(fix, "v1", "boond:action:51")
    store.mark_written(fix, "v1", ACE)

    assert store.links_of(OPPORTUNITY) == [before]
    assert before.score == 0.95


def test_a_written_fix_creates_a_missing_link(store: MappingStore) -> None:
    fix = Subject(OPPORTUNITY, Action.PIPELINE_UPDATE)
    store.propose(fix, "v1", target=ACE)
    store.validate(fix, "v1", "boond:action:51")
    store.mark_written(fix, "v1", ACE)
    (link,) = store.links_of(OPPORTUNITY)
    assert link.partner_central == ACE and link.score is None


def test_a_pipeline_update_awaiting_confirmation_is_not_replaced(store: MappingStore) -> None:
    update = Subject(ACE, Action.PIPELINE_UPDATE)
    store.propose(update, "v1", target=OPPORTUNITY)
    store.validate(update, "v1", "boond:action:50")
    store.await_confirmation(update, "v1", confirmation())
    assert store.propose(update, "v2", target=OPPORTUNITY) is False

    store.mark_written(update, "v1", OPPORTUNITY)
    assert store.propose(update, "v2", target=OPPORTUNITY) is True
    renewed = store.get(update)
    assert renewed is not None and renewed.confirmation is None and renewed.review is None


def test_ace_choices_are_kept_and_cleared_with_the_version(store: MappingStore) -> None:
    choices = {"industry": "Energy - Power and Utilities", "monthly_aws_spend": 8000}
    store.propose(TO_ACE, "v1", ace=choices)
    first = store.get(TO_ACE)
    assert first is not None and first.ace == choices
    store.propose(TO_ACE, "v2")
    second = store.get(TO_ACE)
    assert second is not None and second.ace is None


def test_claim_reserves_a_validated_write_for_one_run(table: "Table") -> None:
    now = "2026-12-18T10:00:00+00:00"
    store = MappingStore(table, clock=lambda: now)
    subject = Subject(partner_central("lead", "eng-1"), Action.LEAD_TO_BOOND)
    store.propose(subject, "v1")
    assert not store.claim(subject, "v1")  # not validated yet
    store.validate(subject, "v1", "boond:action:9")
    assert store.claim(subject, "v1", seconds=60)
    assert not store.claim(subject, "v1")
    assert not store.claim(subject, "v2")
    later = MappingStore(table, clock=lambda: "2026-12-18T10:02:00+00:00")
    assert later.claim(subject, "v1")


def test_remember_created_keeps_the_object_until_written(table: "Table") -> None:
    store = MappingStore(table)
    subject = Subject(partner_central("lead", "eng-1"), Action.LEAD_TO_BOOND)
    store.propose(subject, "v1")
    with pytest.raises(TransitionRefused, match="la proposition a changé"):
        store.remember_created(subject, "v1", boond("company", 5))
    store.validate(subject, "v1", "boond:action:9")
    store.claim(subject, "v1")
    store.remember_created(subject, "v1", boond("company", 5))
    proposal = store.get(subject)
    assert proposal is not None and proposal.created == boond("company", 5)
    store.mark_written(subject, "v1", boond("company", 5))
    item = table.get_item(Key=subject.key)["Item"]
    assert "created" not in item and "lease_until" not in item
