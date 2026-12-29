"""Guardrail: nothing is written to Partner Central without two human validations.

First validation: the salesperson sets "ACE validé" on the Boond action of the proposal
(``boond_partner_central.review``). Second validation: Partner Central prepares the write and
waits; the salesperson sets "ACE confirmé" on the Boond action that copies it
(``boond_partner_central.confirmation``).

One exception, for customer accounts (``boond_partner_central.account_push``): the AWS
Partner Central agent cannot create them. The second validation is then given on a Boond
action that lists exactly the accounts to create, and the connector creates them itself, with
``CreateCustomerAccount`` only, in that module only.

A partner may also decide, once and for customer accounts only, that no validation is asked for
(``Settings.push_automatic``, off by default, ``boond_partner_central.account_sync``). That module
records the decision under its own author and reaches Partner Central only through
``CustomerAccountWriter``; it can neither touch a lead or an opportunity, nor delete an account.

The same holds for prospects created from Boond leads (``Settings.prospects_automatic``, off by
default, ``boond_partner_central.prospect_sync``): that module creates prospects and asks AWS to
enrich them; it can neither change nor disqualify one, nor touch an opportunity.

These tests check that each step is mandatory, that only these two gestures unlock a write,
and that no other code can unlock it.
"""

import ast
import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import botocore.session
import pytest
from boond_fakes import FakeBoond
from botocore import xform_name
from pc_fakes import WRITTEN, agent_over, approvals, write_requested

import boond_partner_central
from boond_partner_central.account_batches import propose_batches
from boond_partner_central.account_push import (
    CustomerAccountWriter,
    request_confirmations,
    write_confirmed,
)
from boond_partner_central.confirmation import (
    CONFIRMATION_TTL,
    Relay,
    request_confirmation,
    sync_confirmations,
    to_request,
)
from boond_partner_central.mappings import (
    Action,
    Confirmation,
    MappingStore,
    Ref,
    State,
    Subject,
    boond,
    partner_central,
)
from boond_partner_central.review import propose_for_review, sync_decisions
from boond_partner_central.review_queue import BoondReviewQueue, Draft
from boond_partner_central.settings import Settings

if TYPE_CHECKING:
    from types_boto3_dynamodb.service_resource import Table

SOURCE = Path(boond_partner_central.__file__).parent
OPPORTUNITY = boond("opportunity", 2986)
PIPELINE = Subject(partner_central("opportunity", "O1"), Action.PIPELINE_UPDATE)
INSTRUCTION = "Dans le catalog Sandbox, remplace NextSteps de O1 par « Atelier »."
ASKED = datetime(2026, 12, 17, 12, tzinfo=UTC)
SESSION = "session-550e8400-e29b-41d4-a716-446655440000"
VALIDATED, REFUSED, TO_CONFIRM, CONFIRMED = 4, 5, 6, 7


def run(coroutine: Any) -> Any:
    return asyncio.run(coroutine)


def modules_using(attribute: str, *, outside: str | None = None) -> set[str]:
    """Modules of ``boond_partner_central`` that call or read ``x.attribute``."""
    found = set()
    for path in SOURCE.rglob("*.py"):
        module = path.relative_to(SOURCE).as_posix()
        if outside and module.startswith(outside):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        if any(isinstance(n, ast.Attribute) and n.attr == attribute for n in ast.walk(tree)):
            found.add(module)
    return found


@pytest.mark.parametrize(
    ("attribute", "only_in"),
    [
        # First validation: decision read in Boond, or the partner's own (accounts, prospects).
        ("validate", {"review.py", "account_sync.py", "prospect_sync.py"}),
        ("request_write", {"confirmation.py"}),  # only write request to Partner Central
        ("await_confirmation", {"confirmation.py", "account_push.py"}),
        ("APPROVE", {"confirmation.py"}),  # only approval, after "ACE confirmé"
        # Partner Central: after "ACE confirmé"; Boond (leads): after "ACE validé".
        (
            "mark_written",
            {
                "confirmation.py",
                "lead_boond.py",
                "account_push.py",
                "account_sync.py",
                "prospect_sync.py",
            },
        ),
    ],
)
def test_only_the_two_human_gestures_unlock_a_write(attribute: str, only_in: set[str]) -> None:
    assert modules_using(attribute) == only_in


def test_no_code_writes_to_partner_central_directly() -> None:
    """Outside the demo dataset, no write operation of the Selling API is called, but four.

    All writes go through the AWS Partner Central agent (MCP), which waits for the second
    validation. The only exceptions: ``CreateCustomerAccount`` and ``UpdateCustomerAccount``,
    which the agent cannot make, in ``account_push`` alone; ``CreateEngagement`` and
    ``StartProspectingFromEngagementTask``, in ``prospect_sync`` alone. The demo
    dataset (``boond_partner_central/demo``) writes to ``Sandbox``.
    """
    model = botocore.session.get_session().get_service_model("partnercentral-selling")
    reads = ("Get", "List", "Search")
    writes = {xform_name(name) for name in model.operation_names if not name.startswith(reads)}
    assert "create_opportunity" in writes and "update_opportunity" in writes
    used = {name: modules_using(name, outside="demo/") for name in sorted(writes)}
    direct = {name: modules for name, modules in used.items() if modules}
    assert direct == {
        "create_customer_account": {"account_push.py"},
        "update_customer_account": {"account_push.py"},
        "create_engagement": {"prospect_sync.py"},
        "start_prospecting_from_engagement_task": {"prospect_sync.py"},
    }


def actions_named_in(*modules: str) -> set[str]:
    return {
        node.attr
        for module in modules
        for node in ast.walk(ast.parse((SOURCE / module).read_text(encoding="utf-8")))
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "Action"
    }


def test_automatic_prospects_are_off_by_default_and_touch_nothing_else() -> None:
    assert Settings(partner="Exemple", boond_states={}).prospects_automatic is False
    assert modules_using("prospects_automatic") == {"prospect_sync.py"}
    modules = ("prospect_plan.py", "prospect_sync.py", "prospect_notes.py")
    assert actions_named_in(*modules) == {"OPPORTUNITY_TO_LEAD"}


def test_automatic_writes_are_off_by_default_and_for_customer_accounts_only() -> None:
    assert Settings(partner="Exemple", boond_states={}).push_automatic is False
    # The update of an account exists only for the automatic mapping.
    assert modules_using("push_automatic") == {"account_sync.py", "account_map.py"}
    assert actions_named_in("account_plan.py", "account_sync.py") == {"ACCOUNT_TO_PC"}


@pytest.fixture
def boond_api() -> FakeBoond:
    return FakeBoond()


@pytest.fixture
def queue(boond_api: FakeBoond) -> BoondReviewQueue:
    return BoondReviewQueue(boond_api)


@pytest.fixture
def store(table: "Table") -> MappingStore:
    return MappingStore(table)


def proposal_in(store: MappingStore, state: State) -> Any:
    store.propose(PIPELINE, "v1", target=OPPORTUNITY)
    if state is State.REFUSED:
        store.refuse(PIPELINE, "v1", "boond:action:50")
    if state in (State.VALIDATED, State.CONFIRMING, State.WRITTEN):
        store.validate(PIPELINE, "v1", "boond:action:50")
    if state is State.CONFIRMING:
        waiting = Confirmation(boond("action", 60), SESSION, ("tooluse_1",), ASKED.isoformat())
        store.await_confirmation(PIPELINE, "v1", waiting)
    if state is State.WRITTEN:
        store.mark_written(PIPELINE, "v1", OPPORTUNITY)
    proposal = store.get(PIPELINE)
    assert proposal is not None and proposal.state is state
    return proposal


@pytest.mark.parametrize("state", [State.PROPOSED, State.REFUSED, State.CONFIRMING, State.WRITTEN])
def test_without_validation_n1_nothing_is_sent_to_partner_central(
    store: MappingStore, queue: BoondReviewQueue, state: State
) -> None:
    pc, client = agent_over(write_requested())
    relay = Relay(store, queue, pc, None, now=lambda: ASKED)
    with pytest.raises(ValueError, match="pas validée"):
        run(request_confirmation(relay, proposal_in(store, state), INSTRUCTION))
    assert client.calls == []


def test_a_write_needs_both_human_validations(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    pc, client = agent_over(write_requested(), WRITTEN)
    relay = Relay(store, queue, pc, None, now=lambda: ASKED)

    def ask_partner_central() -> Any:
        proposal = store.get(PIPELINE)
        assert proposal is not None
        return run(request_confirmation(relay, proposal, INSTRUCTION))

    def relay_answers() -> None:
        run(sync_confirmations(relay))

    # The agent proposes: the proposal waits for the salesperson, nothing is sent.
    draft = Draft(PIPELINE, "v1", "Corriger les prochaines étapes de O1.", OPPORTUNITY)
    review = run(propose_for_review(store, queue, draft, None))
    with pytest.raises(ValueError, match="pas validée"):
        ask_partner_central()
    assert client.calls == []

    # First validation: Partner Central prepares the write, without writing anything.
    boond_api.decide(review, "ACE validé")
    run(sync_decisions(store, queue))
    confirmation = ask_partner_central()
    assert [name for name, _ in client.calls] == ["sendMessage"]
    assert approvals(client) == []

    # Without "ACE confirmé" alone on the confirmation action, nothing is approved.
    flags = boond_api.flags_on(confirmation)
    wrong_gestures: list[tuple[set[int], set[int]]] = [
        (boond_api.flags_on(review), {CONFIRMED}),  # confirmed on the wrong action
        (flags, {VALIDATED}),  # flag of the first validation
        (flags, {CONFIRMED, REFUSED}),  # contradictory decision
    ]
    for on, added in wrong_gestures:
        on.update(added)
        relay_answers()
        assert approvals(client) == []
        waiting = store.get(PIPELINE)
        assert waiting is not None and waiting.state is State.CONFIRMING

    # Second validation: only "ACE confirmé" remains, the write is approved once.
    flags.difference_update({REFUSED, VALIDATED, TO_CONFIRM})
    relay_answers()
    assert approvals(client) == ["tooluse_1"]
    written = store.get(PIPELINE)
    assert written is not None and written.state is State.WRITTEN

    relay_answers()  # nothing to replay
    assert approvals(client) == ["tooluse_1"]


def test_a_late_confirmation_approves_nothing_and_needs_a_new_one(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    pc, client = agent_over(write_requested(), write_requested("tooluse_2"))
    now = ASKED
    relay = Relay(store, queue, pc, None, now=lambda: now)
    first = run(request_confirmation(relay, proposal_in(store, State.VALIDATED), INSTRUCTION))

    # "ACE confirmé" set after the Partner Central session: nothing is approved.
    boond_api.flags_on(first).symmetric_difference_update({TO_CONFIRM, CONFIRMED})
    now = ASKED + CONFIRMATION_TTL
    run(sync_confirmations(relay))
    assert approvals(client) == []

    # The write is requested again, and waits for a new "ACE confirmé".
    (again,) = to_request(store)
    second = run(request_confirmation(relay, again, INSTRUCTION))
    run(sync_confirmations(relay))
    assert approvals(client) == []
    assert boond_api.flags_on(second) == {TO_CONFIRM}


# ---- Customer accounts: second validation in Boond, then a direct write ----


class Selling:
    def __init__(self) -> None:
        self.created: list[str] = []

    def create_customer_account(self, **arguments: Any) -> dict[str, str]:
        self.created.append(arguments["PartnerAccountIdentifier"])
        return {"Id": f"cust-new-{len(self.created)}"}


def test_a_customer_account_needs_both_human_validations(
    store: MappingStore, queue: BoondReviewQueue, boond_api: FakeBoond
) -> None:
    boond_api.company(7541, name="Brisach Santé", country="France", state=1)
    settings = Settings(partner="Exemple", boond_states={}, push_company_states=(1,))
    selling = Selling()
    writer = CustomerAccountWriter(selling, "Sandbox")  # type: ignore[arg-type]
    validator = boond("resource", 1)

    class Reader:
        catalog = "Sandbox"

        def list_customer_accounts(self) -> list[dict[str, Any]]:
            return []

    def push() -> None:
        run(write_confirmed(store, queue, writer, settings, validator))

    # The batch is proposed in Boond: nothing is sent.
    run(propose_batches(store, queue, Reader(), settings, validator))  # type: ignore[arg-type]
    (review,) = [boond("action", ident) for ident in boond_api.actions]
    push()
    assert selling.created == []

    # First validation: the exact accounts are shown for confirmation, nothing is sent.
    boond_api.decide(review, "ACE validé")
    run(sync_decisions(store, queue))
    (posted,) = run(request_confirmations(store, queue, settings, validator, "Sandbox")).posted
    confirmation = Ref.parse(posted)
    push()
    assert selling.created == []

    # Without "ACE confirmé" alone on the confirmation action, nothing is created.
    flags = boond_api.flags_on(confirmation)
    wrong_gestures: list[tuple[set[int], set[int]]] = [
        (boond_api.flags_on(review), {CONFIRMED}),  # confirmed on the batch action
        (flags, {VALIDATED}),  # flag of the first validation
        (flags, {CONFIRMED, REFUSED}),  # contradictory decision
    ]
    for on, added in wrong_gestures:
        on.update(added)
        push()
        assert selling.created == []

    # Second validation: only "ACE confirmé" remains, the account is created once.
    flags.difference_update({REFUSED, VALIDATED, TO_CONFIRM})
    push()
    assert selling.created == ["BOOND-CSOC7541"]
    push()
    assert selling.created == ["BOOND-CSOC7541"]
