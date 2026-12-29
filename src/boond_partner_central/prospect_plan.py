"""What to do with each Boond lead: link it to a prospect AWS knows, or create one.

The prospects of the catalog are compared with each Boond lead that has none yet, from the
strongest clue to the weakest: the Boond identifier the prospect carries, the e-mail of the
contact, then the company (``boond_partner_central.matching``). A sure match is linked, an
uncertain one is asked to the salesperson, and only a lead that matches nothing is to be
created: Partner Central cannot delete a prospect.

Reads only. A failure to read the prospects stops everything: with a partial list, a prospect
AWS already knows would be created again.
"""

import asyncio
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from typing import Final

from boond_partner_central.ace_draft import BoondFacts, country_code, read_facts
from boond_partner_central.boond_records import BoondReadError
from boond_partner_central.leads import Lead
from boond_partner_central.mappings import Action, MappingStore, Proposal, Ref, State, Subject
from boond_partner_central.matching import FLOOR, CompanyFacts, Score, score
from boond_partner_central.partner_central_reader import PartnerCentralReader
from boond_partner_central.prospect_draft import (
    ProspectPayload,
    boond_source,
    prospect_problems,
)
from boond_partner_central.prospect_leads import AwsOpportunity
from boond_partner_central.review_queue import ToolCaller

CONCURRENCY: Final = 4
"""Boond records, or prospects, read at the same time."""
SAME_SOURCE: Final = Score(1.0, ("créé depuis cette opportunité Boond",))
SAME_EMAIL: Final = Score(0.99, ("même adresse e-mail de contact",))


@dataclass(frozen=True)
class Match:
    opportunity: Ref
    lead: Ref
    score: Score

    @property
    def version(self) -> str:
        """Version of the proposal: a match with another prospect is another question."""
        return f"match-{self.lead.id}"


@dataclass
class ProspectPlan:
    link: list[Match] = field(default_factory=list)
    ask: list[Match] = field(default_factory=list)
    """Uncertain matches, for the salesperson."""
    create: list[ProspectPayload] = field(default_factory=list)
    incomplete: list[tuple[Ref, tuple[str, ...]]] = field(default_factory=list)
    """Leads with no match that cannot be created, with what to fix in Boond."""
    unreadable: int = 0
    postponed: int = 0
    """Leads close to one that this run creates: compared with it by the next run."""


def _company(facts: BoondFacts) -> CompanyFacts:
    customer, contact = facts.customer, facts.contact
    return CompanyFacts(
        name=customer.name if customer else "",
        website=customer.website if customer else "",
        emails=(contact.email,) if contact and contact.email else (),
        country=(country_code(customer.country) or "") if customer else "",
    )


def _score(facts: BoondFacts, lead: Lead) -> Score:
    if boond_source(lead.source_id) == facts.opportunity:
        return SAME_SOURCE
    email = facts.contact.email if facts.contact else ""
    if email and lead.contact is not None and lead.contact.email == email:
        return SAME_EMAIL
    return score(_company(facts), lead.facts)


def best_match(facts: BoondFacts, leads: Iterable[Lead], refused: Ref | None) -> Match | None:
    """The closest prospect, from ``matching.FLOOR`` up; ``refused`` was turned down."""
    scored = [(_score(facts, lead), lead) for lead in leads if lead.ref != refused]
    kept = [(found, lead) for found, lead in scored if found.value >= FLOOR]
    if not kept:
        return None
    found, lead = max(kept, key=lambda item: (item[0].value, item[1].version, item[1].ref.id))
    return Match(facts.opportunity, lead.ref, found)


async def read_prospects(reader: PartnerCentralReader) -> list[Lead]:
    """Every prospect of the catalog, with its customer and contact."""
    limit = asyncio.Semaphore(CONCURRENCY)

    async def one(ident: str) -> Lead:
        async with limit:
            return Lead.from_engagement(await asyncio.to_thread(reader.get_lead, ident))

    summaries = await asyncio.to_thread(reader.list_leads)
    return list(await asyncio.gather(*(one(str(summary["Id"])) for summary in summaries)))


async def _facts(client: ToolCaller, found: Sequence[AwsOpportunity]) -> list[BoondFacts | None]:
    limit = asyncio.Semaphore(CONCURRENCY)

    async def one(opportunity: Ref) -> BoondFacts | None:
        async with limit:
            try:
                return await read_facts(client, opportunity)
            except BoondReadError:
                return None

    return list(await asyncio.gather(*(one(item.ref) for item in found)))


def _refused(proposal: Proposal | None) -> Ref | None:
    """Prospect that the salesperson said is another one."""
    if proposal is None or proposal.state is not State.REFUSED:
        return None
    return proposal.target


def _creating(proposal: Proposal | None) -> bool:
    """Whether a creation was decided, then interrupted: the question is not asked again."""
    decided = proposal is not None and proposal.state is State.VALIDATED
    return decided and proposal is not None and proposal.target is None


def _close(payload: ProspectPayload, others: Iterable[ProspectPayload]) -> bool:
    return any(
        payload.email == other.email or score(payload.facts, other.facts).value >= FLOOR
        for other in others
    )


def _place(
    plan: ProspectPlan, facts: BoondFacts, leads: list[Lead], before: Proposal | None
) -> None:
    refused = _refused(before)
    match = best_match(facts, leads, refused)
    if match is not None and match.score.certain:
        plan.link.append(match)
    elif match is not None and refused is None and not _creating(before):
        plan.ask.append(match)
    else:
        # No match, or the salesperson has already said that a close prospect is another one.
        payload = ProspectPayload.of(facts)
        if payload is None:
            plan.incomplete.append((facts.opportunity, tuple(prospect_problems(facts))))
        elif _close(payload, plan.create):
            plan.postponed += 1
        else:
            plan.create.append(payload)


async def plan_prospects(
    store: MappingStore,
    client: ToolCaller,
    reader: PartnerCentralReader,
    found: Iterable[AwsOpportunity],
) -> ProspectPlan:
    """What to do with the leads of ``found`` that have no prospect yet."""
    waiting = [item for item in found if item.is_prospect and item.lead is None]
    plan = ProspectPlan()
    if not waiting:
        return plan
    leads = await read_prospects(reader)
    for item, facts in zip(waiting, await _facts(client, waiting), strict=True):
        if facts is None:
            plan.unreadable += 1
            continue
        subject = Subject(item.ref, Action.OPPORTUNITY_TO_LEAD)
        proposal = await asyncio.to_thread(store.get, subject)
        _place(plan, replace(facts, opportunity=item.ref), leads, proposal)
    return plan
