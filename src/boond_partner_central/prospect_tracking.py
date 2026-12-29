"""What AWS says of the prospects linked to a Boond lead, on the Boond opportunity.

**Enrichment.** AWS enriches a new prospect on its own within seconds. One that is still not
enriched at the next run is submitted to AWS, in batches of ``BATCH`` prospects, and only once:
the table keeps the task (``pk`` = the prospect, ``sk`` = ``prospecting``). A later run reads that
task: AWS either succeeded, or a note says why it failed.

**Notes.** Once AWS knows something of the customer, the Boond opportunity gets a dated note: the
scores, the programs and the recommended motion, which is the next step for the salesperson. A new
note comes only when a tracked value changes (``enrichment_snapshots``, kept by opportunity). An
empty enrichment gives no note.

**End.** An opportunity declared in ACE is followed there, no longer as a prospect. If it is lost
first, a note proposes to disqualify the prospect: a person does it in Partner Central.
"""

import asyncio
import hashlib
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any, Final

from boond_partner_central import journal
from boond_partner_central.boond_records import BoondReadError, attribute, read_record
from boond_partner_central.enrichment_snapshots import (
    EnrichmentSnapshots,
    Reading,
    Snapshot,
    changes,
    fingerprint,
)
from boond_partner_central.enrichment_tracking import lead_tracked
from boond_partner_central.leads import MOTION_LABELS, Lead
from boond_partner_central.mappings import (
    PARTITION_KEY,
    SORT_KEY,
    Action,
    MappingStore,
    Ref,
    State,
)
from boond_partner_central.prospect_leads import (
    AwsOpportunity,
    aws_leads,
    linked,
    open_in_scope,
)
from boond_partner_central.prospect_notes import Kind, post, post_once
from boond_partner_central.prospect_sync import ProspectDesk, ProspectSync, sync_prospects
from boond_partner_central.settings import Settings

TASK: Final = "prospecting"
"""Sort key of the enrichment requested for a prospect."""
BATCH: Final = 100
"""Prospects per request, the most Partner Central takes."""
FAILED: Final = "FAILED"
CLOSED_LOST: Final = "Closed Lost"


@dataclass
class ProspectTracking:
    """What a run did."""

    noted: list[str] = field(default_factory=list)
    """Boond opportunities that got a note about the enrichment."""
    unchanged: int = 0
    empty: int = 0
    """Prospects that AWS answered about with nothing."""
    submitted: int = 0
    pending: int = 0
    """Prospects that AWS is enriching."""
    failed: int = 0
    """Prospects that AWS could not enrich."""
    lost: int = 0
    """Prospects to disqualify, newly noted."""
    unreported: int = 0
    more: bool = False
    """``Settings.enrichment_notes_per_run`` reached: the next run goes on."""


def _today() -> date:
    return datetime.now(UTC).date()


@dataclass
class _Tracker:
    desk: ProspectDesk
    most: int
    today: date = field(default_factory=_today)
    done: ProspectTracking = field(default_factory=ProspectTracking)

    @property
    def store(self) -> MappingStore:
        return self.desk.store

    async def note(self, item: AwsOpportunity, lead: Lead) -> None:
        """Post what AWS knows on one opportunity, if it is new."""
        company = item.boond.company
        if company is None:
            return
        snapshots = EnrichmentSnapshots(self.store.table)
        previous = await asyncio.to_thread(snapshots.get, item.ref)
        tracked = lead_tracked(lead.enrichment)
        if previous is not None and previous.fingerprint == fingerprint(tracked):
            self.done.unchanged += 1
            return
        if len(self.done.noted) >= self.most:
            self.done.more = True
            return
        reading = Reading(item.ref, company, tracked, lead.version)
        if not await asyncio.to_thread(snapshots.claim, reading, previous):
            self.done.unchanged += 1  # another run has just noted it
            return
        if not await post(self.desk.queue, item.ref, self._lines(lead, tracked, previous)):
            await asyncio.to_thread(snapshots.release, item.ref, tracked, previous)
            self.done.unreported += 1
            return
        self.done.noted.append(item.ref.key)
        journal.record(
            "enrichment.noted",
            subject=item.ref.key,
            company=company.key,
            kind="first" if previous is None else "changed",
        )

    def _lines(
        self, lead: Lead, tracked: Mapping[str, Any], previous: Snapshot | None
    ) -> list[str]:
        texts = self.desk.queue.texts
        heading = texts.enrichment_first if previous is None else texts.enrichment_changed
        found = [] if previous is None else changes(previous.tracked, tracked)
        return [
            texts.fill(heading, date=f"{self.today:%d/%m/%Y}"),
            texts.fill(texts.prospect_known, lead=lead.ref.id, company=lead.company),
            *([*found, ""] if found else []),
            *lead.enrichment.lines(),
            "",
            texts.fill(texts.prospect_motion, motion=MOTION_LABELS[lead.motion]),
            "",
            texts.fill(texts.enrichment_footer),
        ]

    async def requested(self, lead: Ref, items: list[AwsOpportunity]) -> bool:
        """Follow the enrichment asked for ``lead``; ``False`` if none was."""
        task = await asyncio.to_thread(_task_of, self.store, lead)
        if task is None:
            return False
        reader = self.desk.sources.partner_central
        status, reason = await asyncio.to_thread(reader.get_prospecting_status, task, lead.id)
        if status != FAILED:
            self.done.pending += 1
            return True
        self.done.failed += 1
        texts = self.desk.queue.texts
        lines = [
            texts.fill(texts.prospect_heading, lead=lead.id),
            texts.fill(texts.prospect_not_enriched, reason=reason or texts.unknown_value),
        ]
        for item in items:
            await post_once(self.store, self.desk.queue, item.ref, Kind.NOT_ENRICHED, lines)
        return True

    async def submit(self, leads: list[Ref]) -> None:
        """Ask AWS to enrich ``leads``, and remember the task of each one."""
        for start in range(0, len(leads), BATCH):
            batch = sorted(lead.id for lead in leads[start : start + BATCH])
            # Same prospects, same token: an interrupted run does not ask twice.
            token = hashlib.sha256(",".join(batch).encode()).hexdigest()[:32]
            name = f"Boond {self.today:%Y-%m-%d}"
            task = await asyncio.to_thread(self.desk.writer.enrich, batch, name, token)
            await asyncio.to_thread(_remember, self.store, batch, task)
            self.done.submitted += len(batch)

    async def lost(self, still_open: Collection[Ref], states: Mapping[int, str]) -> None:
        """Propose to disqualify the prospect of each lost opportunity, once."""
        for opportunity, lead in await asyncio.to_thread(_linked_leads, self.store):
            declared = await asyncio.to_thread(linked, self.store, opportunity, "opportunity")
            if opportunity in still_open or declared is not None:
                continue
            if await self._stage(opportunity, states) != CLOSED_LOST:
                continue
            texts = self.desk.queue.texts
            lines = [
                texts.fill(texts.prospect_heading, lead=lead.id),
                texts.fill(texts.prospect_lost, lead=lead.id),
            ]
            if await post_once(self.store, self.desk.queue, opportunity, Kind.LOST, lines):
                self.done.lost += 1

    async def _stage(self, opportunity: Ref, states: Mapping[int, str]) -> str | None:
        client = self.desk.sources.boond
        try:
            data = await read_record(client, "boond_opportunities_information", opportunity.id)
        except BoondReadError:
            return None  # deleted from Boond since
        state = attribute(data, "state")
        return states.get(int(state)) if state.isdecimal() else None


def _task_of(store: MappingStore, lead: Ref) -> str | None:
    key = {PARTITION_KEY: lead.key, SORT_KEY: TASK}
    item = store.table.get_item(Key=key, ConsistentRead=True).get("Item")
    return str(item["task"]) if item else None


def _remember(store: MappingStore, leads: Iterable[str], task: str) -> None:
    for ident in leads:
        key = Ref.parse(f"pc#lead#{ident}").key
        store.table.put_item(Item={PARTITION_KEY: key, SORT_KEY: TASK, "task": task})


def _linked_leads(store: MappingStore) -> list[tuple[Ref, Ref]]:
    """Boond opportunities linked to a prospect, with it."""
    return [
        (proposal.source, proposal.target)
        for proposal in store.in_state(State.WRITTEN)
        if proposal.action is Action.OPPORTUNITY_TO_LEAD and proposal.target is not None
    ]


async def track_prospects(
    desk: ProspectDesk,
    settings: Settings,
    found: Iterable[AwsOpportunity],
    new: Collection[Ref] = (),
) -> ProspectTracking:
    """Follow the prospects of ``found``; ``new``: created by this run, not enriched yet."""
    tracker = _Tracker(desk, settings.enrichment_notes_per_run)
    opened = list(found)
    by_lead: dict[Ref, list[AwsOpportunity]] = {}
    for item in opened:
        if item.lead is not None and not item.declared and item.lead not in new:
            by_lead.setdefault(item.lead, []).append(item)
    to_submit = []
    for ref, items in by_lead.items():
        reader = desk.sources.partner_central
        lead = Lead.from_engagement(await asyncio.to_thread(reader.get_lead, ref.id))
        if not lead.prospected:
            if not await tracker.requested(ref, items):
                to_submit.append(ref)
        elif lead.enrichment.empty:
            tracker.done.empty += 1
        else:
            for item in items:
                await tracker.note(item, lead)
    await tracker.submit(to_submit)
    await tracker.lost({item.ref for item in opened}, settings.boond_states)
    return tracker.done


async def follow_prospects(
    desk: ProspectDesk, settings: Settings
) -> tuple[ProspectSync, ProspectTracking]:
    """The whole step of a nightly run: link or create the prospects, then follow them."""
    opened = await open_in_scope(desk.sources.boond, settings)
    synced = await sync_prospects(desk, settings, await aws_leads(desk.store, opened, settings))
    # Read again: the links have just changed.
    found = await aws_leads(desk.store, opened, settings)
    return synced, await track_prospects(desk, settings, found, synced.new_leads)
