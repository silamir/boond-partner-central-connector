"""First validation queue in Boond: propose, then carry the decisions back.

A proposal is recorded in the links and proposals table (``boond_partner_central.mappings``),
then posted in Boond (``boond_partner_central.review_queue``), where a salesperson validates or
refuses it. On the next run, ``sync_decisions`` carries these decisions back to the table:
nothing is written to Partner Central without a ``validated`` proposal. Several proposals may
share one action (a batch, ``boond_partner_central.account_batches``): its decision covers them
all.
"""

import asyncio
from collections import defaultdict
from dataclasses import dataclass, field

from boond_partner_central.mappings import MappingStore, Proposal, Ref, State, TransitionRefused
from boond_partner_central.review_queue import BoondReviewQueue, Draft, Verdict


async def propose_for_review(
    store: MappingStore,
    queue: BoondReviewQueue,
    proposal: "Draft",
    validator: Ref | None,
) -> Ref | None:
    """Record the proposal and post its validation action in Boond.

    Return the action where the salesperson decides, or ``None`` if a decision prevents
    proposing again. A new version replaces the previous one, whose action loses the
    "ACE à valider" flag. If Boond fails after the proposal is recorded, the same proposal
    made on the next run posts the missing action.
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
    """Carry the decisions made in Boond since the last run back to the table.

    All decisions are recorded before any flag is touched: a Boond failure at that point
    leaves no decision behind.
    """
    proposed = await asyncio.to_thread(lambda: list(store.in_state(State.PROPOSED)))
    awaiting: dict[Ref, list[Proposal]] = defaultdict(list)
    for proposal in proposed:
        if proposal.review is not None:
            awaiting[proposal.review].append(proposal)  # a batch shares one action
    verdicts = await queue.verdicts(awaiting)
    decisions = Decisions()
    decided: list[Ref] = []
    for review, proposals in awaiting.items():
        verdict = verdicts.get(review, Verdict.PENDING)
        if verdict is Verdict.PENDING:
            decisions.pending += len(proposals)
            continue
        decide = store.validate if verdict is Verdict.VALIDATED else store.refuse
        done = decisions.validated if verdict is Verdict.VALIDATED else decisions.refused
        for proposal in proposals:
            try:
                await asyncio.to_thread(
                    decide, proposal.subject, proposal.version, f"boond:action:{review.id}"
                )
            except TransitionRefused:
                continue
            done.append(proposal.subject.describe(proposal.version))
        decided.append(review)
    await queue.close(decided)
    return decisions
