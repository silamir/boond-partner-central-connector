import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from boond_fakes import FakeBoond
from mcp.shared.exceptions import MCPError
from pc_fakes import (
    SESSION,
    WRITTEN,
    FakeClient,
    agent_over,
    answered,
    done,
    said,
    use,
    write_requested,
)

from boond_partner_central import confirmation as module
from boond_partner_central.agent.partner_central_agent import PROCEED, PendingWrite, Reply
from boond_partner_central.confirmation import (
    REFUSAL,
    Confirmations,
    Relay,
    render_writes,
    request_confirmation,
    sync_confirmations,
)
from boond_partner_central.mappings import (
    Action,
    MappingStore,
    Proposal,
    State,
    Subject,
    TransitionRefused,
    boond,
    partner_central,
)
from boond_partner_central.review_queue import BoondReviewQueue

if TYPE_CHECKING:
    from types_boto3_dynamodb.service_resource import Table

OPPORTUNITY = boond("opportunity", 2986)
ACE = partner_central("opportunity", "O1")
VALIDATOR = boond("resource", 1)
PIPELINE = Subject(ACE, Action.PIPELINE_UPDATE)
LEAD_IN = Subject(partner_central("lead", "eng-1"), Action.LEAD_TO_BOOND)
ASKED = datetime(2026, 12, 17, 12, tzinfo=UTC)
LATER = ASKED + timedelta(hours=10)
INSTRUCTION = "Dans le catalog Sandbox, remplace NextSteps de O1 par « Atelier »."


def run(coroutine: Any) -> Any:
    return asyncio.run(coroutine)


@pytest.fixture
def boond_api() -> FakeBoond:
    return FakeBoond()


@pytest.fixture
def queue(boond_api: FakeBoond) -> BoondReviewQueue:
    return BoondReviewQueue(boond_api)


@pytest.fixture
def store(table: "Table") -> MappingStore:
    return MappingStore(table)


def validated(
    store: MappingStore, subject: Subject = PIPELINE, target: Any = OPPORTUNITY
) -> Proposal:
    store.propose(subject, "v1", target=target)
    store.validate(subject, "v1", "boond:action:50")
    proposal = store.get(subject)
    assert proposal is not None
    return proposal


def ask(
    store: MappingStore, queue: BoondReviewQueue, *answers: Any, proposal: Proposal | None = None
) -> tuple[Any, FakeClient]:
    pc, client = agent_over(*answers)
    relay = Relay(store, queue, pc, VALIDATOR, now=lambda: ASKED)
    action = run(request_confirmation(relay, proposal or validated(store), INSTRUCTION))
    return action, client


def sync(
    store: MappingStore,
    queue: BoondReviewQueue,
    *answers: Any,
    at: datetime = LATER,
    **kwargs: Any,
) -> tuple[Confirmations, FakeClient]:
    pc, client = agent_over(*answers)
    relay = Relay(store, queue, pc, VALIDATOR, now=lambda: at)
    return run(sync_confirmations(relay, **kwargs)), client


def test_the_exact_write_is_copied_into_boond_for_confirmation(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    action, client = ask(store, queue, write_requested())

    assert action == boond("action", 100)
    created = boond_api.actions["100"]["arguments"]
    assert created["opportunityId"] == "2986"
    text = created["text"]
    assert text.startswith("Co-sell AWS · Mettre à jour l'opportunité ACE · à confirmer<br>")
    assert "Écriture Partner Central : update_opportunity_enhanced<br>" in text
    assert "- Identifier : O1<br>- LifeCycle.NextSteps : Atelier<br>" in text
    assert boond_api.flags_on(action) == {6}
    assert client.sent() == [{"session": None, "content": [{"type": "text", "text": INSTRUCTION}]}]

    proposal = store.get(PIPELINE)
    assert proposal is not None and proposal.state is State.CONFIRMING
    assert proposal.confirmation is not None
    assert proposal.confirmation.action == action
    assert proposal.confirmation.session_id == SESSION
    assert proposal.confirmation.tool_use_ids == ("tooluse_1",)
    assert proposal.confirmation.requested_at == "2026-12-17T12:00:00+00:00"


def test_only_a_validated_proposal_can_be_sent_to_partner_central(
    store: MappingStore, queue: BoondReviewQueue
) -> None:
    store.propose(PIPELINE, "v1", target=OPPORTUNITY)
    proposal = store.get(PIPELINE)
    with pytest.raises(ValueError, match="pas validée"):
        ask(store, queue, proposal=proposal)


@pytest.mark.parametrize(
    ("replies", "code"),
    [
        (
            (answered(said("Rien à changer.")), answered(said("Toujours rien."))),
            "no_write_requested",
        ),
        ((answered(said("Catalog inconnu."), status="error"),), "pc_error"),
    ],
)
def test_no_pending_write_puts_the_proposal_in_error(
    store: MappingStore,
    queue: BoondReviewQueue,
    boond_api: FakeBoond,
    replies: tuple[Any, ...],
    code: str,
) -> None:
    action, client = ask(store, queue, *replies)
    assert action is None
    assert len(client.sent()) == len(replies)  # only one nudge, and none after an error
    proposal = store.get(PIPELINE)
    assert proposal is not None
    assert (proposal.state, proposal.error_code) == (State.ERROR, code)
    assert boond_api.actions == {}


def test_a_boond_failure_while_posting_puts_the_proposal_in_error(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    boond_api.errors["boond_actions_create"] = "BoondManager API 500"
    action, _ = ask(store, queue, write_requested())
    assert action is None
    proposal = store.get(PIPELINE)
    assert proposal is not None and proposal.error_code == "confirmation_not_posted"


def test_a_write_asked_in_text_is_prepared_after_one_nudge(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    action, client = ask(store, queue, answered(said("Confirmez-vous ?")), write_requested())
    assert action is not None
    assert client.sent()[1]["content"] == [{"type": "text", "text": PROCEED}]
    assert boond_api.flags_on(action) == {6}  # the write still waits for the salesperson


def test_a_proposal_in_error_can_ask_again(store: MappingStore, queue: BoondReviewQueue) -> None:
    ask(store, queue, answered(said("Rien.")), answered(said("Rien.")))
    proposal = store.get(PIPELINE)
    action, _ = ask(store, queue, write_requested(), proposal=proposal)
    again = store.get(PIPELINE)
    assert action is not None and again is not None
    assert (again.state, again.error_code) == (State.CONFIRMING, None)


def test_nothing_is_approved_while_the_seller_has_not_answered(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    action, _ = ask(store, queue, write_requested())
    done_, client = sync(store, queue)
    assert done_ == Confirmations(pending=1)
    assert client.calls == []
    assert boond_api.flags_on(action) == {6}
    proposal = store.get(PIPELINE)
    assert proposal is not None and proposal.state is State.CONFIRMING


def test_a_confirmation_in_boond_approves_the_write_in_the_same_session(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    action, _ = ask(store, queue, write_requested())
    boond_api.decide(action, "ACE confirmé", replacing="ACE à confirmer")

    done_, client = sync(store, queue, WRITTEN)

    assert done_.written == ["pc#opportunity#O1 pipeline_update v1"]
    assert client.sent() == [
        {
            "session": SESSION,
            "content": [
                {"type": "tool_approval_response", "toolUseId": "tooluse_1", "decision": "approve"}
            ],
        }
    ]
    proposal = store.get(PIPELINE)
    assert proposal is not None and proposal.state is State.WRITTEN
    assert [link.partner_central for link in store.links_of(OPPORTUNITY)] == [ACE]
    assert boond_api.flags_on(action) == {7}


def test_every_pending_write_of_the_confirmation_is_approved(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    two = answered(
        use("a", "update_opportunity_enhanced", Identifier="O1"),
        use("b", "update_opportunity_enhanced", Identifier="O1"),
        status="requires_approval",
    )
    action, _ = ask(store, queue, two)
    boond_api.decide(action, "ACE confirmé", keep_pending=True)

    done_, client = sync(store, queue, answered(done("a")), WRITTEN)

    assert [block["content"][0]["toolUseId"] for block in client.sent()] == ["a", "b"]
    assert len(done_.written) == 1
    assert boond_api.flags_on(action) == {7}  # "ACE à confirmer" removed


def test_a_refusal_in_boond_rejects_the_write_and_is_final(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    action, _ = ask(store, queue, write_requested())
    boond_api.decide(action, "ACE refusé", replacing="ACE à confirmer")

    done_, client = sync(store, queue, answered(said("Annulé.")))

    assert done_.refused == ["pc#opportunity#O1 pipeline_update v1"]
    assert client.sent()[0]["content"] == [
        {
            "type": "tool_approval_response",
            "toolUseId": "tooluse_1",
            "decision": "reject",
            "message": REFUSAL,
        }
    ]
    proposal = store.get(PIPELINE)
    assert proposal is not None
    assert (proposal.state, proposal.updated_by) == (State.REFUSED, f"boond:action:{action.id}")


def test_a_refusal_holds_even_if_the_partner_central_session_is_gone(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    action, _ = ask(store, queue, write_requested())
    boond_api.decide(action, "ACE refusé", replacing="ACE à confirmer")
    gone = MCPError(-32602, "session expirée")

    done_, _ = sync(store, queue, gone)

    assert len(done_.refused) == 1
    proposal = store.get(PIPELINE)
    assert proposal is not None and proposal.state is State.REFUSED


def test_an_unanswered_request_expires_before_the_session(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    action, _ = ask(store, queue, write_requested())

    done_, client = sync(store, queue, at=ASKED + module.CONFIRMATION_TTL)

    assert done_.expired == ["pc#opportunity#O1 pipeline_update v1"]
    assert client.calls == []
    proposal = store.get(PIPELINE)
    assert proposal is not None
    assert (proposal.state, proposal.error_code) == (State.ERROR, "confirmation_expired")
    assert boond_api.flags_on(action) == set()


def test_a_confirmation_given_too_late_is_not_passed_on(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    action, _ = ask(store, queue, write_requested())
    boond_api.decide(action, "ACE confirmé", replacing="ACE à confirmer")

    done_, client = sync(store, queue, at=ASKED + module.CONFIRMATION_TTL)

    assert done_.expired == ["pc#opportunity#O1 pipeline_update v1"]
    assert client.calls == []
    proposal = store.get(PIPELINE)
    assert proposal is not None
    assert (proposal.state, proposal.error_code) == (State.ERROR, module.EXPIRED)


def test_only_validated_and_expired_proposals_are_to_request(
    store: MappingStore, queue: BoondReviewQueue
) -> None:
    ask(store, queue, write_requested())
    sync(store, queue, at=ASKED + module.CONFIRMATION_TTL)
    failed = Subject(OPPORTUNITY, Action.OPPORTUNITY_TO_ACE)
    validated(store, failed, None)
    store.mark_error(failed, "v1", "draft_incomplete")
    fresh = Subject(partner_central("opportunity", "O2"), Action.PIPELINE_UPDATE)
    validated(store, fresh, boond("opportunity", 3))

    assert {proposal.subject for proposal in module.to_request(store)} == {PIPELINE, fresh}


def test_an_expired_proposal_is_asked_again_with_a_new_confirmation(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    first, _ = ask(store, queue, write_requested())
    sync(store, queue, at=ASKED + module.CONFIRMATION_TTL)
    (expired,) = module.to_request(store)

    second, client = ask(store, queue, write_requested("tooluse_2"), proposal=expired)

    assert second is not None and second != first
    assert boond_api.flags_on(first) == set()
    assert boond_api.flags_on(second) == {6}
    assert len(client.sent()) == 1
    proposal = store.get(PIPELINE)
    assert proposal is not None
    assert (proposal.state, proposal.error_code) == (State.CONFIRMING, None)


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        (MCPError(-32602, "session expirée"), "confirmation_failed"),
        (answered(said("Échec."), status="error"), "write_failed"),
    ],
)
def test_a_failed_approval_puts_the_proposal_in_error(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond, answer: Any, code: str
) -> None:
    action, _ = ask(store, queue, write_requested())
    boond_api.decide(action, "ACE confirmé", replacing="ACE à confirmer")

    done_, _ = sync(store, queue, answer)

    assert done_.failed == ["pc#opportunity#O1 pipeline_update v1"]
    proposal = store.get(PIPELINE)
    assert proposal is not None and proposal.error_code == code


def test_a_write_without_known_target_is_not_marked_written(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    proposal = validated(store, LEAD_IN, target=None)
    action, _ = ask(store, queue, write_requested(), proposal=proposal)
    assert boond_api.actions[action.id]["arguments"]["resourceId"] == "1"
    boond_api.decide(action, "ACE confirmé", replacing="ACE à confirmer")

    done_, _ = sync(store, queue, WRITTEN)

    assert len(done_.failed) == 1
    after = store.get(LEAD_IN)
    assert after is not None and after.error_code == "target_unknown"


def test_the_written_target_can_come_from_the_reply(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    proposal = validated(store, LEAD_IN, target=None)
    action, _ = ask(store, queue, write_requested(), proposal=proposal)
    boond_api.decide(action, "ACE confirmé", replacing="ACE à confirmer")
    seen: list[Reply] = []

    def created_company(proposal: Proposal, reply: Reply) -> Any:
        seen.append(reply)
        return boond("company", 7540)

    done_, _ = sync(store, queue, WRITTEN, target_of=created_company)

    assert len(done_.written) == 1 and seen[0].text == "Opportunité O1 mise à jour."


def test_a_further_write_asks_the_seller_again(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    first, _ = ask(store, queue, write_requested())
    boond_api.decide(first, "ACE confirmé", replacing="ACE à confirmer")

    done_, _ = sync(store, queue, write_requested("tooluse_2"))

    assert done_.pending == 1
    proposal = store.get(PIPELINE)
    assert proposal is not None and proposal.confirmation is not None
    assert proposal.state is State.CONFIRMING
    assert proposal.confirmation.tool_use_ids == ("tooluse_2",)
    second = proposal.confirmation.action
    assert second != first and boond_api.flags_on(second) == {6}


def test_a_further_write_that_cannot_be_posted_fails(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    first, _ = ask(store, queue, write_requested())
    boond_api.decide(first, "ACE confirmé", replacing="ACE à confirmer")
    boond_api.errors["boond_actions_create"] = "BoondManager API 500"

    done_, _ = sync(store, queue, write_requested("tooluse_2"))

    proposal = store.get(PIPELINE)
    assert len(done_.failed) == 1
    assert proposal is not None and proposal.error_code == "confirmation_not_posted"


def test_a_proposal_changed_since_reading_is_skipped(
    store: MappingStore,
    queue: BoondReviewQueue,
    boond_api: FakeBoond,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    action, _ = ask(store, queue, write_requested())
    boond_api.decide(action, "ACE confirmé", replacing="ACE à confirmer")

    def changed(*args: object) -> None:
        raise TransitionRefused("version remplacée")

    monkeypatch.setattr(store, "mark_written", changed)
    done_, _ = sync(store, queue, WRITTEN)
    assert done_ == Confirmations()


def test_writes_are_shown_field_by_field() -> None:
    writes = [
        PendingWrite(
            "a",
            "create_opportunity",
            {"payload": {"Customer": {"Name": "Altiplano"}, "Tags": ["x", {"k": 1}]}},
        ),
        PendingWrite("b", "submit", {"payload": "brut", "Identifier": "O1"}),
    ]
    assert render_writes(writes) == [
        "Écriture Partner Central : create_opportunity",
        "- Customer.Name : Altiplano",
        "- Tags[1] : x",
        "- Tags[2].k : 1",
        "Écriture Partner Central : submit",
        "- payload : brut",
        "- Identifier : O1",
    ]


def test_gaps_with_the_validated_draft_come_first() -> None:
    writes = [
        PendingWrite("a", "opportunity_creator", {"payload": {"Title": "Data", "Stage": "B"}})
    ]
    expected = {"Title": "Data", "Stage": "A", "NationalSecurity": "No"}
    assert render_writes(writes, module.gaps_with(expected)) == [
        "Écarts avec le brouillon validé (validation n° 1) :",
        "- retiré : NationalSecurity (No)",
        "- modifié : Stage : A → B",
        "",
        "Écriture Partner Central : opportunity_creator",
        "- Title : Data",
        "- Stage : B",
    ]
    assert render_writes(writes, module.gaps_with({"Title": "Data", "Stage": "B"}))[:2] == [
        "Aucun écart avec le brouillon validé (validation n° 1).",
        "",
    ]


def test_the_draft_is_compared_in_the_confirmation_posted_in_boond(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    pc, _ = agent_over(write_requested())
    relay = Relay(store, queue, pc, VALIDATOR, now=lambda: ASKED)
    expected = {"Identifier": "O1", "LifeCycle": {"NextSteps": "Atelier"}, "Extra": "x"}
    run(request_confirmation(relay, validated(store), INSTRUCTION, module.gaps_with(expected)))
    text = boond_api.actions["100"]["arguments"]["text"]
    assert "Écarts avec le brouillon validé (validation n° 1) :<br>- retiré : Extra (x)" in text


TO_ACE = Subject(OPPORTUNITY, Action.OPPORTUNITY_TO_ACE)


def reporting(store: MappingStore, queue: BoondReviewQueue, fails: bool = False) -> Any:
    reported: list[tuple[str, str]] = []

    async def after_write(proposal: Proposal, target: Any) -> None:
        if fails:
            raise ValueError("Boond indisponible")
        reported.append((proposal.subject.source.key, target.key))

    pc, _ = agent_over()
    return Relay(store, queue, pc, VALIDATOR, after_write=after_write), reported


def test_a_validated_link_is_written_without_partner_central(
    store: MappingStore, queue: BoondReviewQueue
) -> None:
    relay, reported = reporting(store, queue)
    assert run(module.link_without_write(relay, validated(store, TO_ACE, ACE)))
    written = store.get(TO_ACE)
    assert written is not None and written.state is State.WRITTEN and written.target == ACE
    assert reported == [(OPPORTUNITY.key, ACE.key)]


def test_an_ace_opportunity_found_by_its_boond_id_is_linked(
    store: MappingStore, queue: BoondReviewQueue
) -> None:
    relay, reported = reporting(store, queue)
    assert run(module.link_without_write(relay, validated(store, TO_ACE, None), ACE))
    assert reported == [(OPPORTUNITY.key, ACE.key)]


def test_a_link_needs_a_validated_link_only_proposal(
    store: MappingStore, queue: BoondReviewQueue
) -> None:
    relay, reported = reporting(store, queue)
    assert not run(module.link_without_write(relay, validated(store, TO_ACE, None)))
    assert not run(module.link_without_write(relay, validated(store, PIPELINE, ACE)))
    store.propose(Subject(boond("opportunity", 8), Action.OPPORTUNITY_TO_ACE), "v1", target=ACE)
    proposed = store.get(Subject(boond("opportunity", 8), Action.OPPORTUNITY_TO_ACE))
    assert proposed is not None
    assert not run(module.link_without_write(relay, proposed))
    assert reported == []


def test_only_a_validated_fix_closes_without_a_write(
    store: MappingStore, queue: BoondReviewQueue
) -> None:
    relay, reported = reporting(store, queue)
    assert not run(module.nothing_to_write(relay, validated(store, TO_ACE, ACE)))
    proposed_fix = Subject(partner_central("opportunity", "O2"), Action.PIPELINE_UPDATE)
    store.propose(proposed_fix, "v1", target=OPPORTUNITY)
    proposed = store.get(proposed_fix)
    assert proposed is not None
    assert not run(module.nothing_to_write(relay, proposed))
    assert reported == []

    assert run(module.nothing_to_write(relay, validated(store)))
    closed = store.get(PIPELINE)
    assert closed is not None and closed.state is State.WRITTEN
    assert len(reported) == 1


def test_a_failed_report_keeps_the_write(store: MappingStore, queue: BoondReviewQueue) -> None:
    relay, _ = reporting(store, queue, fails=True)
    assert run(module.link_without_write(relay, validated(store, TO_ACE, ACE)))
    written = store.get(TO_ACE)
    assert written is not None and written.state is State.WRITTEN


@pytest.mark.parametrize("fails", [False, True])
def test_a_confirmed_write_is_reported_once_written(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond, fails: bool
) -> None:
    action, _ = ask(store, queue, write_requested())
    boond_api.decide(action, "ACE confirmé", replacing="ACE à confirmer")
    relay, reported = reporting(store, queue, fails=fails)
    pc, _ = agent_over(WRITTEN)
    relay = Relay(store, queue, pc, VALIDATOR, now=lambda: LATER, after_write=relay.after_write)

    done_ = run(sync_confirmations(relay))

    assert done_.written == ["pc#opportunity#O1 pipeline_update v1"]
    assert done_.unreported == (["pc#opportunity#O1 pipeline_update v1"] if fails else [])
    assert reported == ([] if fails else [(ACE.key, OPPORTUNITY.key)])


CREATED = partner_central("opportunity", "O7654321")
SUBMIT = "Soumets O7654321 à AWS."


def submission_requested(tool_use_id: str = "tooluse_s1") -> Any:
    request = {"tool_use_id": tool_use_id, "tool_name": "submit_opportunity", "input": {}}
    return answered(
        {"type": "tool_approval_request", "content": {"text": json.dumps(request)}},
        status="requires_approval",
    )


def creating(
    store: MappingStore,
    queue: BoondReviewQueue,
    boond_api: FakeBoond,
    *answers: Any,
    follow: str | None = SUBMIT,
    at: datetime = LATER,
) -> tuple[Confirmations, FakeClient]:
    """Creation confirmed in Boond, then the Partner Central replies from the approval onward."""
    proposal = validated(store, TO_ACE, None)
    action, _ = ask(store, queue, write_requested(), proposal=proposal)
    boond_api.decide(action, "ACE confirmé", replacing="ACE à confirmer")
    pc, client = agent_over(*answers)
    relay = Relay(store, queue, pc, VALIDATOR, now=lambda: at, follow_up=lambda p, t: follow)
    return run(sync_confirmations(relay, target_of=lambda p, r: CREATED)), client


def test_a_creation_is_followed_by_its_own_submission_confirmation(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    done_, client = creating(store, queue, boond_api, WRITTEN, submission_requested())
    assert done_.pending == 1 and done_.written == []
    assert client.sent()[1]["content"] == [{"type": "text", "text": SUBMIT}]
    waiting = store.get(TO_ACE)
    assert waiting is not None and waiting.state is State.CONFIRMING
    assert waiting.confirmation is not None and waiting.confirmation.created == CREATED
    assert "submit_opportunity" in boond_api.actions["101"]["arguments"]["text"]

    boond_api.decide(boond("action", 101), "ACE confirmé", replacing="ACE à confirmer")
    pc, _ = agent_over(answered(said("Soumise.")))
    relay = Relay(store, queue, pc, VALIDATOR, now=lambda: LATER, follow_up=lambda p, t: SUBMIT)
    done_ = run(sync_confirmations(relay, target_of=lambda p, r: None))
    assert done_.written == ["boond#opportunity#2986 opportunity_to_ace v1"]
    written = store.get(TO_ACE)
    assert written is not None and written.state is State.WRITTEN and written.target == CREATED


def test_without_follow_up_the_creation_is_written_at_once(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    done_, _ = creating(store, queue, boond_api, WRITTEN, follow=None)
    assert done_.written == ["boond#opportunity#2986 opportunity_to_ace v1"]


@pytest.mark.parametrize(
    "answers",
    [
        (answered(said("Pas prête.")), answered(said("Toujours pas."))),
        (MCPError(-32000, "indisponible"),),
    ],
)
def test_a_submission_partner_central_does_not_prepare_leaves_the_creation_written(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond, answers: Any
) -> None:
    done_, _ = creating(store, queue, boond_api, WRITTEN, *answers)
    assert done_.incomplete == ["boond#opportunity#2986 opportunity_to_ace v1"]
    written = store.get(TO_ACE)
    assert written is not None and written.state is State.WRITTEN and written.target == CREATED


def waiting_submission(store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond) -> Any:
    creating(store, queue, boond_api, WRITTEN, submission_requested())
    return boond("action", 101)


@pytest.mark.parametrize(
    ("gesture", "answers", "at", "bucket"),
    [
        ("ACE refusé", (answered(said("Rejeté.")),), LATER, "refused"),
        (None, (), LATER + timedelta(hours=48), "expired"),
        ("ACE confirmé", (MCPError(-32000, "session perdue"),), LATER, "failed"),
    ],
)
def test_a_submission_that_does_not_happen_keeps_the_creation_link(
    store: MappingStore,
    queue: BoondReviewQueue,
    boond_api: FakeBoond,
    gesture: str | None,
    answers: Any,
    at: datetime,
    bucket: str,
) -> None:
    action = waiting_submission(store, queue, boond_api)
    if gesture:
        boond_api.decide(action, gesture, replacing="ACE à confirmer")
    done_, _ = sync(store, queue, *answers, at=at)
    assert getattr(done_, bucket) == ["boond#opportunity#2986 opportunity_to_ace v1"]
    assert done_.incomplete == ["boond#opportunity#2986 opportunity_to_ace v1"]
    kept = store.get(TO_ACE)
    assert kept is not None and kept.state is State.WRITTEN and kept.target == CREATED


def test_a_submission_confirmation_that_cannot_be_posted_keeps_the_creation_link(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    proposal = validated(store, TO_ACE, None)
    action, _ = ask(store, queue, write_requested(), proposal=proposal)
    boond_api.decide(action, "ACE confirmé", replacing="ACE à confirmer")
    boond_api.errors["boond_actions_create"] = "503 Boond indisponible"
    pc, _ = agent_over(WRITTEN, submission_requested())
    relay = Relay(store, queue, pc, VALIDATOR, now=lambda: LATER, follow_up=lambda p, t: SUBMIT)
    done_ = run(sync_confirmations(relay, target_of=lambda p, r: CREATED))
    assert done_.incomplete == ["boond#opportunity#2986 opportunity_to_ace v1"]
    kept = store.get(TO_ACE)
    assert kept is not None and kept.state is State.WRITTEN
