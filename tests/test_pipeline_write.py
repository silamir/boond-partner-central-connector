"""Writing a validated pipeline fix to ACE."""

import asyncio
import dataclasses
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from boond_fakes import FakeBoond
from botocore.exceptions import ClientError
from partner import BOOND_STATES
from pc_fakes import agent_over, answered, done, use

from boond_partner_central.ace_write import report_in_boond
from boond_partner_central.agent.partner_central_agent import PendingWrite
from boond_partner_central.confirmation import EXPIRED, NOT_AS_ASKED, Relay
from boond_partner_central.mappings import (
    Action,
    MappingStore,
    Proposal,
    State,
    Subject,
    boond,
    partner_central,
)
from boond_partner_central.pipeline_write import (
    UPDATE_TOOL,
    PipelineWrites,
    accepts,
    request_pipeline_writes,
    sides,
)
from boond_partner_central.review_queue import BoondReviewQueue
from boond_partner_central.texts import DEFAULT_TEXTS

if TYPE_CHECKING:
    from types_boto3_dynamodb.service_resource import Table

NOW = datetime(2026, 12, 18, 9, tzinfo=UTC)
OPPORTUNITY = boond("opportunity", 7)
ACE = partner_central("opportunity", "O1")
FIX = Subject(OPPORTUNITY, Action.PIPELINE_UPDATE)
DESCRIBED = "boond#opportunity#7 pipeline_update v1"


def run(coroutine: Any) -> Any:
    return asyncio.run(coroutine)


class FakeAceReader:
    def __init__(self, **life_cycle: Any) -> None:
        self.opportunity: dict[str, Any] = {
            "Id": ACE.id,
            "LifeCycle": {
                "Stage": "Prospect",
                "TargetCloseDate": "2027-01-31",
                "ReviewStatus": "Approved",
                **life_cycle,
            },
            "Project": {"ExpectedCustomerSpend": [{"Amount": "5000"}]},
            "LastModifiedDate": "2026-12-15T10:00:00+00:00",
        }
        self.broken = False

    def get_opportunity(self, identifier: str) -> dict[str, Any]:
        if self.broken or identifier != ACE.id:
            raise ClientError({"Error": {"Code": "ResourceNotFoundException"}}, "GetOpportunity")
        return self.opportunity


def prepared(tool: str, payload: dict[str, Any]) -> Any:
    """Partner Central prepares a write with ``tool`` and waits for an approval."""
    return answered(
        use("t0", "get_full_opportunity", Identifier=ACE.id),
        done("t0"),
        {
            "type": "serverToolUse",
            "content": {
                "toolUseId": "tooluse_1",
                "name": tool,
                "input": json.dumps({"payload": payload}),
            },
        },
        status="requires_approval",
    )


def update_requested(**life_cycle: str) -> Any:
    """Partner Central prepares the update of O1 and waits for an approval."""
    return prepared(UPDATE_TOOL, {"Identifier": ACE.id, "LifeCycle": life_cycle})


@pytest.fixture
def boond_api() -> FakeBoond:
    boond_api = FakeBoond()
    # State 28: "Qualified" in ACE.
    boond_api.opportunity_details(
        7, state=28, closingDate="2027-02-15", updateDate="2026-12-16T10:00:00+0100"
    )
    return boond_api


@pytest.fixture
def store(table: "Table") -> MappingStore:
    return MappingStore(table)


def validated(store: MappingStore, subject: Subject = FIX, target: Any = ACE) -> Proposal:
    store.propose(subject, "v1", target=target)
    store.validate(subject, "v1", "boond:action:50")
    proposal = store.get(subject)
    assert proposal is not None
    return proposal


def writes(
    store: MappingStore, boond_api: FakeBoond, reader: FakeAceReader, *answers: Any
) -> tuple[PipelineWrites, Any]:
    pc, client = agent_over(*answers)
    relay = Relay(store, BoondReviewQueue(boond_api), pc, None)
    done_ = run(request_pipeline_writes(relay, reader, "Sandbox", BOOND_STATES, NOW))  # type: ignore[arg-type]
    return done_, client


def test_a_validated_fix_is_asked_to_partner_central_with_its_fields_only(
    store: MappingStore, boond_api: FakeBoond
) -> None:
    validated(store)
    answer = update_requested(Stage="Qualified", TargetCloseDate="2027-02-15")

    done_, client = writes(store, boond_api, FakeAceReader(), answer)

    assert done_.requested == [DESCRIBED]
    (message,) = client.sent()
    assert message["content"][0]["text"] == (
        "Dans le catalog Sandbox, mets à jour l'opportunité O1 : LifeCycle.Stage = "
        "« Qualified » ; LifeCycle.TargetCloseDate = « 2027-02-15 ». Ne change aucun autre "
        "champ, puis demande l'approbation de la mise à jour."
    )
    proposal = store.get(FIX)
    assert proposal is not None and proposal.state is State.CONFIRMING
    text = boond_api.actions["100"]["arguments"]["text"]
    assert "Changements dans l'opportunité ACE O1 :<br>" in text
    assert "- LifeCycle.Stage : Prospect → Qualified<br>" in text
    assert "- LifeCycle.TargetCloseDate : 2027-01-31 → 2027-02-15<br>" in text
    assert "attention" not in text
    assert "(vide) → O1" not in text  # the identifier is not a change
    assert boond_api.flags_on(boond("action", 100)) == {6}


def test_an_update_doing_less_than_the_fix_is_confirmed_with_a_warning(
    store: MappingStore, boond_api: FakeBoond
) -> None:
    validated(store)
    answer = update_requested(TargetCloseDate="2027-02-15")

    done_, _ = writes(store, boond_api, FakeAceReader(), answer)

    assert done_.requested == [DESCRIBED]
    text = boond_api.actions["100"]["arguments"]["text"]
    assert "- attention : LifeCycle.Stage demandé « Qualified », préparé « (absent) »" in text
    assert "- LifeCycle.TargetCloseDate : 2027-01-31 → 2027-02-15<br>" in text


@pytest.mark.parametrize(
    "answer",
    [
        update_requested(Stage="Committed"),
        # Observed in Sandbox: asked for a stage, the agent prepared the submission to AWS.
        prepared(
            "start_engagement_from_opportunity_task",
            {"Identifier": ACE.id, "AwsSubmission": {"InvolvementType": "Co-Sell"}},
        ),
    ],
)
def test_a_write_other_than_the_fix_is_refused_and_explained_in_boond(
    store: MappingStore, boond_api: FakeBoond, answer: Any
) -> None:
    validated(store)

    done_, client = writes(store, boond_api, FakeAceReader(), answer, answered())

    assert done_.failed == [DESCRIBED]
    refusal = client.sent()[1]["content"][0]
    assert (refusal["toolUseId"], refusal["decision"]) == ("tooluse_1", "reject")
    failed = store.get(FIX)
    assert failed is not None and (failed.state, failed.error_code) == (State.ERROR, NOT_AS_ASKED)
    (note,) = boond_api.actions.values()  # no confirmation: only the note
    assert note["flags"] == set()
    assert note["arguments"]["text"].endswith(DEFAULT_TEXTS.not_prepared)


@pytest.mark.parametrize(
    "pending",
    [
        [],
        [PendingWrite("a", UPDATE_TOOL, {"Identifier": "O1", "LifeCycle": {"Stage": "Qualified"}})]
        * 2,
        [PendingWrite("a", UPDATE_TOOL, {"Identifier": "O9", "LifeCycle": {"Stage": "Qualified"}})],
        [PendingWrite("a", UPDATE_TOOL, {"payload": ["O1"]})],
        [PendingWrite("a", UPDATE_TOOL, {"Identifier": "O1"})],  # changes nothing
    ],
)
def test_only_one_update_of_the_opportunity_within_the_fix_is_accepted(
    pending: list[PendingWrite],
) -> None:
    accept = accepts("O1", {"LifeCycle.Stage": "Qualified"})
    assert not accept(pending)
    good = PendingWrite("a", UPDATE_TOOL, {"Identifier": "O1", "LifeCycle": {"Stage": "Qualified"}})
    assert accept([good])


def test_a_fix_already_in_ace_is_closed_without_a_write(
    store: MappingStore, boond_api: FakeBoond
) -> None:
    validated(store)
    reader = FakeAceReader(Stage="Qualified", TargetCloseDate="2027-02-15")

    done_, client = writes(store, boond_api, reader)

    assert done_.aligned == [DESCRIBED]
    assert client.sent() == []
    closed = store.get(FIX)
    assert closed is not None and closed.state is State.WRITTEN


def test_an_opportunity_under_aws_review_waits(store: MappingStore, boond_api: FakeBoond) -> None:
    validated(store)

    done_, client = writes(store, boond_api, FakeAceReader(ReviewStatus="Submitted"))

    assert done_.waiting == [DESCRIBED]
    assert client.sent() == []
    waiting = store.get(FIX)
    assert waiting is not None and waiting.state is State.VALIDATED


@pytest.mark.parametrize(
    ("boond", "code", "why"),
    [
        (
            {"state": 2},
            "closed_lost_reason",
            DEFAULT_TEXTS.blocked_closed_lost,
        ),  # "Closed Lost" in ACE
        ({"closingDate": "2026-11-30"}, "close_date_past", DEFAULT_TEXTS.blocked_close_date),
    ],
)
def test_a_fix_ace_would_refuse_is_not_asked_and_explained_in_boond(
    store: MappingStore, boond_api: FakeBoond, boond: dict[str, Any], code: str, why: str
) -> None:
    boond_api.opportunities["7"].update(boond)
    validated(store)

    done_, client = writes(store, boond_api, FakeAceReader(Stage="Qualified"))

    assert done_.blocked == [DESCRIBED]
    assert client.sent() == []
    failed = store.get(FIX)
    assert failed is not None and (failed.state, failed.error_code) == (State.ERROR, code)
    (note,) = boond_api.actions.values()
    assert note["arguments"]["opportunityId"] == "7"
    assert note["arguments"]["text"] == (
        f"Co-sell AWS · opportunité ACE O1 non mise à jour<br>{why}"
    )
    assert note["flags"] == set()


def test_a_blocked_fix_without_its_note_stays_in_error(
    store: MappingStore, boond_api: FakeBoond
) -> None:
    boond_api.opportunities["7"]["state"] = 2
    boond_api.errors["boond_actions_create"] = "BoondManager API 503"
    validated(store)

    done_, _ = writes(store, boond_api, FakeAceReader(Stage="Qualified"))

    assert done_.blocked == [DESCRIBED]
    failed = store.get(FIX)
    assert failed is not None and failed.error_code == "closed_lost_reason"


def test_an_unreadable_side_is_retried_next_run(store: MappingStore, boond_api: FakeBoond) -> None:
    validated(store)
    reader = FakeAceReader()
    reader.broken = True
    assert writes(store, boond_api, reader)[0].retry == [DESCRIBED]

    boond_api.errors["boond_opportunities_information"] = "BoondManager API 503"
    assert writes(store, boond_api, FakeAceReader())[0].retry == [DESCRIBED]
    waiting = store.get(FIX)
    assert waiting is not None and waiting.state is State.VALIDATED


def test_a_fix_whose_confirmation_expired_is_requested_again(
    store: MappingStore, boond_api: FakeBoond
) -> None:
    validated(store)
    store.mark_error(FIX, "v1", EXPIRED)
    answer = update_requested(Stage="Qualified", TargetCloseDate="2027-02-15")

    done_, _ = writes(store, boond_api, FakeAceReader(), answer)

    assert done_.requested == [DESCRIBED]


def test_a_request_partner_central_does_not_prepare_is_a_failure(
    store: MappingStore, boond_api: FakeBoond
) -> None:
    validated(store)
    done_, _ = writes(store, boond_api, FakeAceReader(), answered(), answered())
    assert done_.failed == [DESCRIBED]


def test_other_validated_proposals_are_left_to_their_own_flow(
    store: MappingStore, boond_api: FakeBoond
) -> None:
    validated(store, Subject(OPPORTUNITY, Action.OPPORTUNITY_TO_ACE), None)
    assert writes(store, boond_api, FakeAceReader())[0] == PipelineWrites()


def test_a_proposal_changed_since_reading_waits_for_the_next_run(
    store: MappingStore, boond_api: FakeBoond, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale = dataclasses.replace(validated(store), version="v0")
    monkeypatch.setattr(store, "in_state", lambda state: iter([stale]))
    reader = FakeAceReader(Stage="Qualified", TargetCloseDate="2027-02-15")

    assert writes(store, boond_api, reader)[0] == PipelineWrites()
    current = store.get(FIX)
    assert current is not None and current.state is State.VALIDATED


def test_both_sides_are_found_whatever_the_direction(store: MappingStore) -> None:
    assert sides(validated(store)) == (OPPORTUNITY, ACE)
    reverse = Subject(ACE, Action.PIPELINE_UPDATE)
    assert sides(validated(store, reverse, OPPORTUNITY)) == (OPPORTUNITY, ACE)


@pytest.mark.parametrize(
    ("broken", "expected"),
    [
        (
            False,
            "Dans ACE : étape Qualified · date de clôture visée 2027-02-15 · "
            "statut de revue AWS Approved.",
        ),
        (
            True,
            "Dans ACE : étape inconnue · date de clôture visée inconnue · "
            "statut de revue AWS inconnu.",
        ),
    ],
)
def test_a_written_fix_is_reported_on_the_boond_opportunity(
    store: MappingStore, boond_api: FakeBoond, broken: bool, expected: str
) -> None:
    proposal = validated(store)
    reader = FakeAceReader(Stage="Qualified", TargetCloseDate="2027-02-15")
    reader.broken = broken
    report = report_in_boond(BoondReviewQueue(boond_api), reader, "Sandbox", None)  # type: ignore[arg-type]

    run(report(proposal, ACE))

    (note,) = boond_api.actions.values()
    assert note["arguments"]["opportunityId"] == "7"
    lines = note["arguments"]["text"].split("<br>")
    assert lines[0] == "Co-sell AWS · correction de pipeline · opportunité ACE O1"
    assert lines[-1] == expected
