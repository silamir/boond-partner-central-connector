import asyncio
from typing import TYPE_CHECKING, Any

import pytest
from boond_fakes import FakeBoond

from boond_partner_central import review_queue
from boond_partner_central.mappings import (
    Action,
    MappingStore,
    State,
    Subject,
    TransitionRefused,
    boond,
    partner_central,
)
from boond_partner_central.review import propose_for_review, sync_decisions
from boond_partner_central.review_queue import (
    Anchor,
    BoondReviewQueue,
    Draft,
    ReviewError,
    Verdict,
    note_text,
)
from boond_partner_central.texts import DEFAULT_TEXTS

if TYPE_CHECKING:
    from types_boto3_dynamodb.service_resource import Table

OPPORTUNITY = boond("opportunity", 2986)
CONTACT = boond("contact", 2999)
COMPANY = boond("company", 7540)
VALIDATOR = boond("resource", 1)
LEAD = partner_central("lead", "eng-1")
TO_ACE = Subject(OPPORTUNITY, Action.OPPORTUNITY_TO_ACE)
LEAD_IN = Subject(LEAD, Action.LEAD_TO_BOOND)
MAPPING = Subject(COMPANY, Action.ACCOUNT_MAPPING)
PIPELINE = Subject(OPPORTUNITY, Action.PIPELINE_UPDATE)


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


def draft(subject: Subject, version: str = "v1", target: Any = None) -> Draft:
    return Draft(subject, version, "Déclarer « Plateforme data » dans ACE.", target)


def where(queue: BoondReviewQueue, draft: Draft, validator: Any = VALIDATOR) -> Anchor:
    anchor: Anchor = run(queue.anchor_for(draft, validator))
    return anchor


def test_the_action_goes_on_the_boond_record_then_a_contact_then_the_validator(
    queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    assert where(queue, draft(TO_ACE)) == Anchor(OPPORTUNITY)
    assert where(queue, draft(Subject(CONTACT, Action.LEAD_TO_BOOND))) == Anchor(CONTACT)
    assert where(
        queue,
        draft(
            Subject(partner_central("opportunity", "O1"), Action.PIPELINE_UPDATE),
            target=OPPORTUNITY,
        ),
    ) == Anchor(OPPORTUNITY)
    assert where(queue, draft(MAPPING)) == Anchor(CONTACT, COMPANY)
    assert where(queue, draft(LEAD_IN, target=COMPANY)) == Anchor(CONTACT, COMPANY)
    assert where(queue, draft(LEAD_IN, target=partner_central("account", "a"))) == Anchor(VALIDATOR)
    boond_api.company_contacts.clear()
    assert where(queue, draft(MAPPING)) == Anchor(VALIDATOR)
    with pytest.raises(ReviewError, match="aucune ressource"):
        where(queue, draft(LEAD_IN), validator=None)


def test_note_text_is_escaped_html_with_the_instructions() -> None:
    text = note_text(TO_ACE, "v1", "Montant <180 k€>\nClôture : 15/03")
    assert text.startswith(
        "Co-sell AWS · Déclarer l'opportunité dans ACE · à valider<br>"
        "Proposition de l'agent Boond Co-sell Copilot.<br>"
    )
    assert "boond#opportunity#2986 (version v1)" in text
    assert "Montant &lt;180 k€&gt;<br>Clôture : 15/03" in text
    assert text.endswith(DEFAULT_TEXTS.fill(DEFAULT_TEXTS.decide))


def test_a_match_says_which_object_it_links() -> None:
    text = note_text(
        TO_ACE, "v1", "Même client, même projet.", partner_central("opportunity", "O1")
    )
    assert text.startswith(
        "Co-sell AWS · Rapprocher l'opportunité de son opportunité ACE · à valider<br>"
    )
    assert "(version v1).<br>Rapproché de : pc#opportunity#O1.<br>" in text
    mapping = note_text(MAPPING, "v1", "Même SIREN.", partner_central("account", "acc-1"))
    assert mapping.startswith("Co-sell AWS · Rapprocher le compte de Partner Central · à valider")


def post(queue: BoondReviewQueue, subject: Subject, anchor: Anchor, summary: str = "x") -> Any:
    return run(queue.post(Draft(subject, "v1", summary), anchor))


def test_post_creates_a_note_flagged_for_review(
    queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    action = post(queue, TO_ACE, Anchor(OPPORTUNITY), "Déclarer dans ACE.")
    assert action == boond("action", 100)
    created = boond_api.actions["100"]["arguments"]
    assert created["typeOf"] == 50
    assert created["opportunityId"] == "2986"
    assert "companyId" not in created
    assert "title" not in created  # Boond replaces it with the record's name
    assert "Déclarer dans ACE." in created["text"]
    assert boond_api.flags_on(action) == {2}

    contact_action = post(queue, MAPPING, Anchor(CONTACT, COMPANY))
    on_contact = boond_api.actions[contact_action.id]["arguments"]
    assert (on_contact["contactId"], on_contact["companyId"], on_contact["typeOf"]) == (
        "2999",
        "7540",
        60,
    )
    resource_action = post(queue, LEAD_IN, Anchor(VALIDATOR))
    assert boond_api.actions[resource_action.id]["arguments"]["resourceId"] == "1"
    assert boond_api.tools_called().count("boond_flags_search") == 1
    assert boond_api.tools_called().count("boond_application_dictionary") == 3


def test_post_reads_a_structured_id_or_fails_without_one(
    queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    boond_api.structured_ids = True
    boond_api.created_text = "✅ Action créée."
    assert post(queue, TO_ACE, Anchor(OPPORTUNITY)) == boond("action", 100)
    boond_api.structured_ids = False
    with pytest.raises(ReviewError, match="identifiant de l'action introuvable"):
        post(queue, TO_ACE, Anchor(OPPORTUNITY))


@pytest.mark.parametrize("summary", ["  ", "x" * (review_queue.MAX_SUMMARY + 1)])
def test_post_needs_a_summary_of_reasonable_length(queue: BoondReviewQueue, summary: str) -> None:
    with pytest.raises(ValueError, match="résumé"):
        post(queue, TO_ACE, Anchor(OPPORTUNITY), summary)


def test_missing_flags_or_note_type_are_reported() -> None:
    no_flags = BoondReviewQueue(FakeBoond(flags={"ACE à valider": 2}))
    with pytest.raises(ReviewError, match="ACE validé, ACE refusé"):
        post(no_flags, TO_ACE, Anchor(OPPORTUNITY))
    boond_api = FakeBoond()
    boond_api.note_types.pop("opportunity")
    with pytest.raises(ReviewError, match="« Note » absent pour opportunity"):
        post(BoondReviewQueue(boond_api), TO_ACE, Anchor(OPPORTUNITY))


@pytest.mark.parametrize(
    ("message", "expected"), [("422 Unprocessable\ndétail", "422 Unprocessable"), ("", "sans")]
)
def test_gateway_errors_are_raised_with_their_first_line(
    boond_api: FakeBoond, queue: BoondReviewQueue, message: str, expected: str
) -> None:
    boond_api.errors["boond_actions_create"] = message
    with pytest.raises(ReviewError, match=f"boond_actions_create : {expected}"):
        post(queue, TO_ACE, Anchor(OPPORTUNITY))


def test_verdicts_need_exactly_one_decision_flag(
    queue: BoondReviewQueue, boond_api: FakeBoond, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(review_queue, "PAGE_SIZE", 2)
    actions = [post(queue, TO_ACE, Anchor(OPPORTUNITY)) for _ in range(5)]
    validated, refused, both, untouched, other = actions
    boond_api.decide(validated, "ACE validé")
    boond_api.decide(refused, "ACE refusé")
    boond_api.decide(both, "ACE validé")
    boond_api.decide(both, "ACE refusé")
    boond_api.decide(other, "ACE validé")
    verdicts = run(queue.verdicts([validated, refused, both, untouched]))
    assert verdicts == {
        validated: Verdict.VALIDATED,
        refused: Verdict.REFUSED,
        both: Verdict.PENDING,
        untouched: Verdict.PENDING,
    }
    searches = [args for tool, args in boond_api.calls if tool == "boond_actions_search"]
    assert [(args["flags"], args["page"]) for args in searches] == [
        ([4], 1),
        ([4], 2),
        ([5], 1),
    ]


def test_no_review_means_no_search(queue: BoondReviewQueue, boond_api: FakeBoond) -> None:
    assert run(queue.verdicts([])) == {}
    assert boond_api.calls == []


def test_a_proposal_is_posted_once_per_version(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    first = run(propose_for_review(store, queue, draft(TO_ACE), VALIDATOR))
    assert first == boond("action", 100)
    assert run(propose_for_review(store, queue, draft(TO_ACE), VALIDATOR)) == first
    assert len(boond_api.actions) == 1
    stored = store.get(TO_ACE)
    assert stored is not None and stored.review == first


def test_a_new_version_closes_the_previous_action(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    first = run(propose_for_review(store, queue, draft(TO_ACE, "v1"), VALIDATOR))
    second = run(propose_for_review(store, queue, draft(TO_ACE, "v2"), VALIDATOR))
    assert second == boond("action", 101)
    assert boond_api.flags_on(first) == set()
    assert boond_api.flags_on(second) == {2}


def test_a_failed_post_is_retried_by_the_same_proposal(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    boond_api.errors["boond_actions_create"] = "503 indisponible"
    with pytest.raises(ReviewError):
        run(propose_for_review(store, queue, draft(TO_ACE), VALIDATOR))
    stored = store.get(TO_ACE)
    assert stored is not None and stored.review is None
    del boond_api.errors["boond_actions_create"]
    assert run(propose_for_review(store, queue, draft(TO_ACE), VALIDATOR)) == boond("action", 100)


def test_decisions_made_in_boond_reach_the_table(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    yes = run(propose_for_review(store, queue, draft(TO_ACE), VALIDATOR))
    no = run(propose_for_review(store, queue, draft(MAPPING), VALIDATOR))
    run(propose_for_review(store, queue, draft(LEAD_IN), VALIDATOR))
    boond_api.decide(yes, "ACE validé")
    boond_api.decide(no, "ACE refusé")

    decisions = run(sync_decisions(store, queue))

    assert decisions.validated == ["boond#opportunity#2986 opportunity_to_ace v1"]
    assert decisions.refused == ["boond#company#7540 account_mapping v1"]
    assert decisions.pending == 1
    validated, refused = store.get(TO_ACE), store.get(MAPPING)
    assert validated is not None and refused is not None
    assert (validated.state, validated.updated_by) == (State.VALIDATED, "boond:action:100")
    assert (refused.state, refused.updated_by) == (State.REFUSED, "boond:action:101")
    assert boond_api.flags_on(yes) == {4}
    assert boond_api.flags_on(no) == {5}
    assert [p.subject for p in store.in_state(State.VALIDATED)] == [TO_ACE]


def test_only_actions_still_flagged_for_review_lose_the_flag(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    replaced = run(propose_for_review(store, queue, draft(TO_ACE), VALIDATOR))
    kept = run(propose_for_review(store, queue, draft(MAPPING), VALIDATOR))
    boond_api.decide(replaced, "ACE validé")
    boond_api.decide(kept, "ACE refusé", keep_pending=True)

    decisions = run(sync_decisions(store, queue))

    assert (len(decisions.validated), len(decisions.refused)) == (1, 1)
    assert boond_api.flags_on(kept) == {5}
    assert boond_api.tools_called().count("boond_flags_detach") == 1


def test_every_decision_is_recorded_before_boond_flags_are_touched(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    yes = run(propose_for_review(store, queue, draft(TO_ACE), VALIDATOR))
    no = run(propose_for_review(store, queue, draft(MAPPING), VALIDATOR))
    boond_api.decide(yes, "ACE validé", keep_pending=True)
    boond_api.decide(no, "ACE refusé", keep_pending=True)
    boond_api.errors["boond_flags_detach"] = "BoondManager API 500"

    with pytest.raises(ReviewError, match="500"):
        run(sync_decisions(store, queue))

    validated, refused = store.get(TO_ACE), store.get(MAPPING)
    assert validated is not None and validated.state is State.VALIDATED
    assert refused is not None and refused.state is State.REFUSED


def test_a_refused_proposal_is_never_posted_again(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    action = run(propose_for_review(store, queue, draft(TO_ACE, "v1"), VALIDATOR))
    boond_api.decide(action, "ACE refusé")
    run(sync_decisions(store, queue))

    assert run(propose_for_review(store, queue, draft(TO_ACE, "v1"), VALIDATOR)) is None
    assert run(propose_for_review(store, queue, draft(TO_ACE, "v2"), VALIDATOR)) is None
    assert len(boond_api.actions) == 1


def test_a_refused_pipeline_update_can_be_proposed_again_for_a_new_version(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    action = run(propose_for_review(store, queue, draft(PIPELINE, "v1"), VALIDATOR))
    boond_api.decide(action, "ACE refusé")
    run(sync_decisions(store, queue))
    assert run(propose_for_review(store, queue, draft(PIPELINE, "v1"), VALIDATOR)) is None
    assert run(propose_for_review(store, queue, draft(PIPELINE, "v2"), VALIDATOR)) == boond(
        "action", 101
    )


def test_a_decision_on_a_replaced_version_is_ignored(
    store: MappingStore,
    queue: BoondReviewQueue,
    boond_api: FakeBoond,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    action = run(propose_for_review(store, queue, draft(TO_ACE), VALIDATOR))
    boond_api.decide(action, "ACE validé")

    def replaced(*args: object) -> None:
        raise TransitionRefused("version remplacée")

    monkeypatch.setattr(store, "validate", replaced)
    decisions = run(sync_decisions(store, queue))
    assert decisions.validated == []
    assert boond_api.flags_on(action) == {4}


def test_missing_flags_are_created_once() -> None:
    boond_api = FakeBoond(flags={"DEMO": 3, "ACE à valider": 2})
    queue = BoondReviewQueue(boond_api)
    assert run(queue.create_missing_flags()) == [
        "ACE validé",
        "ACE refusé",
        "ACE à confirmer",
        "ACE confirmé",
    ]
    assert run(queue.create_missing_flags()) == []
    assert run(queue.flags()) == review_queue.ReviewFlags(
        pending=2, validated=4, refused=5, to_confirm=6, confirmed=7
    )


def test_a_confirmation_needs_a_write_of_reasonable_size(queue: BoondReviewQueue) -> None:
    with pytest.raises(ValueError, match="écriture vide"):
        run(queue.post_confirmation(TO_ACE, "v1", Anchor(OPPORTUNITY), []))
    too_long = ["x" * (review_queue.MAX_WRITES + 1)]
    with pytest.raises(ValueError, match="écriture vide"):
        run(queue.post_confirmation(TO_ACE, "v1", Anchor(OPPORTUNITY), too_long))
