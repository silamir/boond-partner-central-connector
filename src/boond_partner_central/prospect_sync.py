"""Boond leads linked to their Partner Central prospect, or created as prospects.

``sync_prospects`` carries out the plan of ``prospect_plan``:

- a sure match is linked in the table, and a note on the Boond opportunity says why;
- an uncertain match is asked in Boond, on an action flagged « ACE à valider »: validated, the
    link is recorded; refused, the lead is another prospect, and the next run may create it;
- with ``Settings.prospects_automatic``, a lead that matches nothing is created, **with no human
    validation**: the partner has decided so once, for prospects only. A note says exactly what was
    sent. If something is missing in Boond, a note says what to fix, and nothing is sent.

A link writes nothing to Partner Central. A creation is recorded in the table before it is made,
with an idempotency token: an interrupted run is resumed without creating a prospect twice.
Opportunities keep their two validations, and nothing here can touch them.
"""

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from botocore.exceptions import ClientError

from boond_partner_central.account_batches import SOURCE_CHANGED
from boond_partner_central.account_sources import Sources
from boond_partner_central.mappings import (
    Action,
    MappingStore,
    Proposal,
    Ref,
    State,
    Subject,
    TransitionRefused,
    partner_central,
)
from boond_partner_central.prospect_draft import ProspectPayload
from boond_partner_central.prospect_leads import AwsOpportunity
from boond_partner_central.prospect_notes import NOTE_ERRORS, Kind, post, post_once
from boond_partner_central.prospect_plan import Match, ProspectPlan, plan_prospects
from boond_partner_central.review import propose_for_review
from boond_partner_central.review_queue import BoondReviewQueue, Draft
from boond_partner_central.settings import Settings

if TYPE_CHECKING:
    from types_boto3_partnercentral_selling import PartnerCentralSellingAPIClient

POLICY: Final = "policy:automatic-prospects"
"""Author of the validation in the table: the partner's decision, not a person."""
REFUSALS: Final = frozenset({"ValidationException", "ConflictException"})
"""Partner Central errors about one prospect; any other one stops the creations of the run."""


class ProspectWriter:
    """Writes of prospects with the Selling API: creation and request for an enrichment."""

    def __init__(self, selling: "PartnerCentralSellingAPIClient", catalog: str) -> None:
        self._selling = selling
        self.catalog = catalog

    def create(self, payload: ProspectPayload) -> str:
        """Create the prospect of ``payload``; return its identifier."""
        return str(self._selling.create_engagement(**payload.request(self.catalog))["Id"])

    def enrich(self, leads: list[str], name: str, token: str) -> str:
        """Ask AWS to enrich a batch of prospects; return the identifier of the task."""
        response = self._selling.start_prospecting_from_engagement_task(
            Catalog=self.catalog, Identifiers=leads, TaskName=name, ClientToken=token
        )
        return str(response["TaskId"])


@dataclass(frozen=True)
class ProspectDesk:
    """Where the prospects are read, written and reported."""

    sources: Sources
    queue: BoondReviewQueue
    writer: ProspectWriter

    @property
    def store(self) -> MappingStore:
        return self.sources.store


@dataclass
class ProspectSync:
    """What a run did."""

    linked: list[Match] = field(default_factory=list)
    """Leads linked to a prospect AWS already knew."""
    confirmed: list[str] = field(default_factory=list)
    """Uncertain matches validated by the salesperson."""
    asked: int = 0
    """Uncertain matches waiting for the salesperson."""
    created: list[tuple[ProspectPayload, Ref]] = field(default_factory=list)
    refused: list[tuple[ProspectPayload, str]] = field(default_factory=list)
    """Prospects Partner Central refused, with the error code."""
    incomplete: int = 0
    """Leads to complete in Boond."""
    waiting: int = 0
    """Creations left for the next run."""
    unknown: int = 0
    """Leads with no prospect, when the partner does not create them."""
    unreadable: int = 0
    unreported: int = 0
    """Links, questions and creations that Boond refused to show."""
    stopped: str | None = None
    """Partner Central error that stopped the creations of this run."""

    @property
    def new_leads(self) -> frozenset[Ref]:
        return frozenset(lead for _, lead in self.created)


@dataclass
class _Run:
    desk: ProspectDesk
    done: ProspectSync = field(default_factory=ProspectSync)

    @property
    def store(self) -> MappingStore:
        return self.desk.store

    async def _note(self, opportunity: Ref, lines: list[str]) -> None:
        if not await post(self.desk.queue, opportunity, lines):
            self.done.unreported += 1

    async def _approved(self, opportunity: Ref, version: str, target: Ref | None) -> str | None:
        """Record the decision before acting on it; return the version to write, if any."""
        subject = Subject(opportunity, Action.OPPORTUNITY_TO_LEAD)
        before = await asyncio.to_thread(self.store.get, subject)
        if before is not None and before.state is State.VALIDATED:
            # A creation interrupted before it was recorded: found again, or same token.
            if target is not None or before.version == version:
                return before.version
            await asyncio.to_thread(self.store.mark_error, subject, before.version, SOURCE_CHANGED)
        await asyncio.to_thread(self.store.propose, subject, version, None, target)
        try:
            await asyncio.to_thread(self.store.validate, subject, version, POLICY)
        except TransitionRefused:
            return None  # refused before with the same fields, or decided by another run
        if before is not None and before.state is State.PROPOSED and before.review is not None:
            await self.desk.queue.close([before.review])  # the question no longer arises
        return version

    async def _written(self, opportunity: Ref, version: str, lead: Ref) -> bool:
        """Record the link; ``False`` if another run has just done it."""
        subject = Subject(opportunity, Action.OPPORTUNITY_TO_LEAD)
        try:
            await asyncio.to_thread(self.store.mark_written, subject, version, lead)
        except TransitionRefused:
            return False
        return True

    async def settle(self) -> None:
        """Record the uncertain matches that the salesperson validated."""
        for proposal in await asyncio.to_thread(_validated_matches, self.store):
            if proposal.target is None or not await self._written(
                proposal.source, proposal.version, proposal.target
            ):
                continue
            self.done.confirmed.append(proposal.source.key)
            texts = self.desk.queue.texts
            lines = [
                texts.fill(texts.prospect_heading, lead=proposal.target.id),
                texts.fill(texts.prospect_confirmed, opportunity=proposal.source.id),
            ]
            await self._note(proposal.source, lines)

    async def link(self, match: Match) -> None:
        version = await self._approved(match.opportunity, match.version, match.lead)
        if version is None or not await self._written(match.opportunity, version, match.lead):
            return
        self.done.linked.append(match)
        texts = self.desk.queue.texts
        lines = [
            texts.fill(texts.prospect_heading, lead=match.lead.id),
            texts.fill(
                texts.prospect_linked,
                opportunity=match.opportunity.id,
                reasons=", ".join(match.score.reasons),
            ),
        ]
        await self._note(match.opportunity, lines)

    async def ask(self, match: Match) -> None:
        texts = self.desk.queue.texts
        summary = texts.fill(
            texts.prospect_ask, lead=match.lead.id, reasons=", ".join(match.score.reasons)
        )
        draft = Draft(
            Subject(match.opportunity, Action.OPPORTUNITY_TO_LEAD),
            match.version,
            summary,
            match.lead,
            match.score.value,
        )
        try:
            asked = await propose_for_review(self.store, self.desk.queue, draft, None)
        except NOTE_ERRORS:
            self.done.unreported += 1  # posted by the next run
            return
        self.done.asked += 1 if asked is not None else 0

    async def incomplete(self, opportunity: Ref, problems: Iterable[str]) -> None:
        self.done.incomplete += 1
        texts = self.desk.queue.texts
        lines = [
            texts.fill(texts.prospect_incomplete_heading),
            texts.fill(texts.prospect_incomplete),
            *(f"- {problem}" for problem in problems),
        ]
        await post_once(self.store, self.desk.queue, opportunity, Kind.INCOMPLETE, lines)

    async def create(self, payload: ProspectPayload) -> None:
        opportunity = payload.opportunity
        version = await self._approved(opportunity, payload.version, None)
        if version is None:
            return
        try:
            created = await asyncio.to_thread(self.desk.writer.create, payload)
        except ClientError as error:
            await self._failed(payload, str(error.response["Error"]["Code"]))
            return
        lead = partner_central("lead", created)
        if not await self._written(opportunity, version, lead):
            return
        self.done.created.append((payload, lead))
        texts = self.desk.queue.texts
        lines = [
            texts.fill(texts.prospect_heading, lead=lead.id),
            texts.fill(texts.prospect_created, catalog=self.desk.writer.catalog),
            "",
            *payload.lines(),
            "",
            texts.fill(texts.prospect_next),
        ]
        await self._note(opportunity, lines)

    async def _failed(self, payload: ProspectPayload, code: str) -> None:
        if code not in REFUSALS:
            self.done.stopped = code  # the creation stays validated: same token next time
            return
        subject = Subject(payload.opportunity, Action.OPPORTUNITY_TO_LEAD)
        await asyncio.to_thread(self.store.mark_error, subject, payload.version, code)
        self.done.refused.append((payload, code))
        texts = self.desk.queue.texts
        lines = [
            texts.fill(texts.prospect_incomplete_heading),
            texts.fill(texts.prospect_refused, code=code),
        ]
        await self._note(payload.opportunity, lines)

    async def carry_out(self, plan: ProspectPlan, settings: Settings) -> None:
        self.done.unreadable = plan.unreadable
        for match in plan.link:
            await self.link(match)
        for match in plan.ask:
            await self.ask(match)
        if not settings.prospects_automatic:
            self.done.unknown = len(plan.create) + len(plan.incomplete) + plan.postponed
            return
        for opportunity, problems in plan.incomplete:
            await self.incomplete(opportunity, problems)
        tried = 0
        for payload in plan.create[: settings.prospects_per_run]:
            if self.done.stopped is not None:
                break
            tried += 1
            await self.create(payload)
        stopped = 1 if self.done.stopped is not None else 0
        self.done.waiting = len(plan.create) - tried + stopped + plan.postponed


def _validated_matches(store: MappingStore) -> list[Proposal]:
    return [
        proposal
        for proposal in store.in_state(State.VALIDATED)
        if proposal.action is Action.OPPORTUNITY_TO_LEAD and proposal.target is not None
    ]


async def sync_prospects(
    desk: ProspectDesk, settings: Settings, found: Iterable[AwsOpportunity]
) -> ProspectSync:
    """Link or create the prospects of the Boond leads among ``found``."""
    run = _Run(desk)
    await run.settle()
    settled = set(run.done.confirmed)
    plan = await plan_prospects(
        desk.store,
        desk.sources.boond,
        desk.sources.partner_central,
        [item for item in found if item.ref.key not in settled],
    )
    await run.carry_out(plan, settings)
    return run.done
