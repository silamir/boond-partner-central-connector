"""Garde-fou AGT-05 : rien n'est écrit dans Partner Central sans deux validations humaines.

Validation n° 1 : le commercial pose « ACE validé » sur l'action Boond de la
proposition (``boond_partner_central.review``). Validation n° 2 : Partner Central prépare
l'écriture et attend ; le commercial pose « ACE confirmé » sur l'action Boond
qui la recopie (``boond_partner_central.confirmation``).

Ces tests vérifient que chaque étape est obligatoire, que seuls ces deux gestes
débloquent une écriture, et qu'aucun autre code ne peut la débloquer.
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
from boond_partner_central.confirmation import Relay, request_confirmation, sync_confirmations
from boond_partner_central.mappings import (
    Action,
    Confirmation,
    MappingStore,
    State,
    Subject,
    boond,
    partner_central,
)
from boond_partner_central.review import propose_for_review, sync_decisions
from boond_partner_central.review_queue import BoondReviewQueue, Draft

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
    """Modules de ``boond_partner_central`` qui appellent ou lisent ``x.attribute``."""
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
        ("validate", {"review.py"}),  # validation n° 1 : décision lue dans Boond
        ("request_write", {"confirmation.py"}),  # seule demande d'écriture à Partner Central
        ("await_confirmation", {"confirmation.py"}),
        ("APPROVE", {"confirmation.py"}),  # seule approbation, après « ACE confirmé »
        # Partner Central : après « ACE confirmé » ; Boond (leads) : après « ACE validé ».
        ("mark_written", {"confirmation.py", "lead_boond.py"}),
    ],
)
def test_only_the_two_human_gestures_unlock_a_write(attribute: str, only_in: set[str]) -> None:
    assert modules_using(attribute) == only_in


def test_no_code_writes_to_partner_central_directly() -> None:
    """Hors jeu de démo, aucune opération d'écriture de l'API Selling n'est appelée.

    Les écritures passent toutes par l'agent MCP Partner Central, qui attend la
    validation n° 2. Le jeu de démo (``boond_partner_central/demo``) écrit dans ``Sandbox``.
    """
    model = botocore.session.get_session().get_service_model("partnercentral-selling")
    reads = ("Get", "List", "Search")
    writes = {xform_name(name) for name in model.operation_names if not name.startswith(reads)}
    assert "create_opportunity" in writes and "update_opportunity" in writes
    used = {name: modules_using(name, outside="demo/") for name in sorted(writes)}
    assert {name: modules for name, modules in used.items() if modules} == {}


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
    if state in (State.CONFIRMING, State.WRITTEN):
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

    # L'agent propose : la proposition attend le commercial, rien ne part.
    draft = Draft(PIPELINE, "v1", "Corriger les prochaines étapes de O1.", OPPORTUNITY)
    review = run(propose_for_review(store, queue, draft, None))
    with pytest.raises(ValueError, match="pas validée"):
        ask_partner_central()
    assert client.calls == []

    # Validation n° 1 : Partner Central prépare l'écriture, sans rien écrire.
    boond_api.decide(review, "ACE validé")
    run(sync_decisions(store, queue))
    confirmation = ask_partner_central()
    assert [name for name, _ in client.calls] == ["sendMessage"]
    assert approvals(client) == []

    # Sans « ACE confirmé » seul sur l'action de confirmation, rien n'est approuvé.
    flags = boond_api.flags_on(confirmation)
    wrong_gestures: list[tuple[set[int], set[int]]] = [
        (boond_api.flags_on(review), {CONFIRMED}),  # confirmé sur la mauvaise action
        (flags, {VALIDATED}),  # flag de la validation n° 1
        (flags, {CONFIRMED, REFUSED}),  # décision contradictoire
    ]
    for on, added in wrong_gestures:
        on.update(added)
        relay_answers()
        assert approvals(client) == []
        waiting = store.get(PIPELINE)
        assert waiting is not None and waiting.state is State.CONFIRMING

    # Validation n° 2 : seule « ACE confirmé » reste, l'écriture est approuvée une fois.
    flags.difference_update({REFUSED, VALIDATED, TO_CONFIRM})
    relay_answers()
    assert approvals(client) == ["tooluse_1"]
    written = store.get(PIPELINE)
    assert written is not None and written.state is State.WRITTEN

    relay_answers()  # rien à rejouer
    assert approvals(client) == ["tooluse_1"]
