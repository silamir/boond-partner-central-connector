"""File de validation n° 1 dans Boond (AGT-03) : proposer, puis reporter les décisions.

Une proposition est enregistrée dans la table des propositions
(``boond_partner_central.mappings``) puis posée dans Boond
(``boond_partner_central.review_queue``), où un commercial la valide ou la
refuse. Au run suivant, ``sync_decisions`` reporte ces décisions dans la table :
rien n'est écrit dans Partner Central sans une proposition ``validated``.
"""

import asyncio
from dataclasses import dataclass, field

from boond_partner_central.mappings import MappingStore, Ref, State, TransitionRefused
from boond_partner_central.review_queue import BoondReviewQueue, Draft, Verdict


async def propose_for_review(
    store: MappingStore,
    queue: BoondReviewQueue,
    proposal: "Draft",
    validator: Ref | None,
) -> Ref | None:
    """Enregistre la proposition et pose son action de validation dans Boond.

    Renvoie l'action où le commercial décide, ou ``None`` si une décision
    empêche de reproposer. Une nouvelle version remplace la précédente : son
    action perd « ACE à valider ». Si Boond échoue après l'enregistrement, la
    même proposition faite au run suivant pose l'action manquante.
    """
    subject, version = proposal.subject, proposal.version
    previous = await asyncio.to_thread(store.get, subject)
    created = await asyncio.to_thread(
        store.propose, subject, version, proposal.score, proposal.target, proposal.ace
    )
    if (
        created
        and previous is not None
        and previous.review is not None
        and previous.state is State.PROPOSED
    ):
        await queue.close([previous.review])
    current = await asyncio.to_thread(store.get, subject)
    if current is None or current.version != version or current.state is not State.PROPOSED:
        return None
    if current.review is not None:
        return current.review
    action = await queue.post(proposal, await queue.anchor_for(proposal, validator))
    await asyncio.to_thread(store.attach_review, subject, version, action)
    return action


@dataclass
class Decisions:
    validated: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)
    pending: int = 0


async def sync_decisions(store: MappingStore, queue: BoondReviewQueue) -> Decisions:
    """Reporte dans la table les décisions prises dans Boond depuis le dernier run.

    Toutes les décisions sont reportées avant de toucher aux flags : un échec
    de Boond à ce moment ne laisse aucune décision de côté.
    """
    proposed = await asyncio.to_thread(lambda: list(store.in_state(State.PROPOSED)))
    awaiting = {p.review: p for p in proposed if p.review is not None}
    verdicts = await queue.verdicts(awaiting)
    decisions = Decisions()
    decided: list[Ref] = []
    for review, proposal in awaiting.items():
        verdict = verdicts.get(review, Verdict.PENDING)
        if verdict is Verdict.PENDING:
            decisions.pending += 1
            continue
        decide = store.validate if verdict is Verdict.VALIDATED else store.refuse
        try:
            await asyncio.to_thread(
                decide, proposal.subject, proposal.version, f"boond:action:{review.id}"
            )
        except TransitionRefused:
            continue
        decided.append(review)
        done = decisions.validated if verdict is Verdict.VALIDATED else decisions.refused
        done.append(proposal.subject.describe(proposal.version))
    await queue.close(decided)
    return decisions
