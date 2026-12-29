"""AWS enrichment in Boond, and how it changes over time.

**Customer accounts.** Each run reads every customer account and compares it with what
Boond last received: AWS does not always change the modification date of an account when it
enriches it, so that date cannot say what changed. An account linked to a Boond company, by
its partner identifier (``Settings.account_prefix``) or by a written link, gets a dated note on
that company the first time AWS has recognized it: what AWS knows of the customer, with the
co-sell under way and the next step when the caller gives the account map (``Cosell``). A company
gets one summary, whatever its number of accounts. Afterwards, a
new dated note is posted only when a tracked value changes (``CustomerAccount.tracked``: AWS
status, account planning, scores, programs, category, segment); it starts with what changed.
An account still ``PENDING`` waits for the next run.

**Delay.** Partner Central publishes no event about customer accounts, so the full reading is
the only way to see a change. It is cheap, because a search returns the enrichment with the
account: one call per 100 accounts. A change is therefore noted by the next nightly run, or
by a later one when more than ``Settings.enrichment_notes_per_run`` notes are waiting.

**Leads.** A lead already written to Boond is read again when its modification date in
Partner Central is newer than the last one seen. The first time, its enrichment is only
recorded: the note posted when the lead was written already holds it. Afterwards, a change of
its enrichment gets a dated note on the linked Boond company.

**The table** keeps what was last reported to Boond for each account or lead
(``enrichment_snapshots``): a note is claimed there before it is posted, so two runs never
post the same change twice.

**No validation**: nothing is written to Partner Central, only notes without a flag in Boond,
like the reports of the other writes. ``Settings.enrichment_notes_per_run`` bounds the notes
of one run; the next run posts the others, oldest accounts first.

``recent_changes`` gives the changes of the last days to the account map, and through it to
the Monday digest.
"""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError
from mcp.shared.exceptions import MCPError

from boond_partner_central import journal
from boond_partner_central.account_sources import Sources, flagged_companies
from boond_partner_central.boond_records import BoondReadError, flag_id
from boond_partner_central.customer_accounts import CustomerAccount, EnrichmentStatus, score_label
from boond_partner_central.enrichment_snapshots import (
    EnrichmentSnapshots,
    Reading,
    Snapshot,
    changes,
    fingerprint,
)
from boond_partner_central.leads import Enrichment, Lead, version_of
from boond_partner_central.mappings import MappingStore, Ref, partner_central
from boond_partner_central.partner_central_reader import PartnerCentralReader
from boond_partner_central.review_queue import Anchor, BoondReviewQueue, ReviewError
from boond_partner_central.settings import Settings
from boond_partner_central.texts import Texts


def lead_tracked(enrichment: Enrichment) -> dict[str, Any]:
    """Tracked values of a lead's enrichment: AWS scores and codes only."""
    return {
        "solution": score_label(enrichment.solution_score),
        "marketplace": score_label(enrichment.marketplace_score),
        "readiness": score_label(enrichment.readiness_score),
        "programs": sorted(enrichment.programs),
        "category": enrichment.solution_category,
        "segment": enrichment.segment,
    }


@dataclass(frozen=True)
class Cosell:
    """Co-sell under way with a customer, for its summary: taken from the account map."""

    opportunities: tuple[str, ...] = ()
    """Open ACE opportunities, each with its stage."""
    leads: tuple[str, ...] = ()
    next_action: str = ""


@dataclass
class EnrichmentNotes:
    """What a run did with the AWS enrichment."""

    first: list[str] = field(default_factory=list)
    """Accounts whose first enrichment was noted in Boond."""
    changed: list[str] = field(default_factory=list)
    """Accounts and leads whose change was noted in Boond."""
    recorded: int = 0
    """Leads whose enrichment was recorded with no note (already in Boond)."""
    unchanged: int = 0
    unlinked: int = 0
    """Accounts with no Boond company in scope."""
    pending: int = 0
    """Accounts that AWS is still matching."""
    unknown: int = 0
    """Accounts that AWS did not recognize: nothing to tell about the customer yet."""
    secondary: int = 0
    """Other accounts of a company already summarized."""
    failed: list[str] = field(default_factory=list)
    """Notes refused by Boond: tried again by the next run."""
    more: bool = False
    """``Settings.enrichment_notes_per_run`` reached: the next run goes on."""

    @property
    def noted(self) -> int:
        return len(self.first) + len(self.changed)


NOTE_ERRORS = (ReviewError, BoondReadError, MCPError, ValueError)
"""Failures to post a note in Boond."""


async def post_note(
    queue: BoondReviewQueue, company: Ref, validator: Ref | None, lines: list[str]
) -> Ref:
    """Note without a flag about ``company``: on one of its contacts, else on the validator."""
    contact = await queue.contact_of(company)
    if contact is not None:
        return await queue.post_report(Anchor(contact, company), lines)
    if validator is None:
        raise ReviewError("aucune ressource Boond n'est désignée pour recevoir la note")
    return await queue.post_report(Anchor(validator), lines)


def _today() -> date:
    return datetime.now(UTC).date()


@dataclass
class _Tracker:
    snapshots: EnrichmentSnapshots
    store: MappingStore
    queue: BoondReviewQueue
    validator: Ref | None
    max_notes: int
    cosell: Mapping[Ref, Cosell] | None = None
    """Co-sell of each company; none: the note only tells the customer account."""
    today: date = field(default_factory=_today)
    done: EnrichmentNotes = field(default_factory=EnrichmentNotes)

    @property
    def full(self) -> bool:
        return self.done.noted >= self.max_notes

    def unchanged(self, previous: Snapshot | None, tracked: Mapping[str, Any]) -> bool:
        if previous is not None and previous.fingerprint == fingerprint(tracked):
            self.done.unchanged += 1
            return True
        if self.full:
            self.done.more = True
        return False

    def heading(self, reading: Reading, previous: Snapshot | None) -> str:
        texts = self.queue.texts
        if self.cosell is None or reading.ref.kind != "account":
            return texts.enrichment_changed if previous else texts.enrichment_first
        return texts.summary_changed if previous else texts.summary_first

    async def note(
        self, reading: Reading, title: str, body: list[str], previous: Snapshot | None
    ) -> None:
        """Post a dated note: first enrichment, or change since ``previous``."""
        if not await asyncio.to_thread(self.snapshots.claim, reading, previous):
            self.done.unchanged += 1  # another run has just noted it
            return
        found = [] if previous is None else changes(previous.tracked, reading.tracked)
        texts = self.queue.texts
        heading = self.heading(reading, previous)
        lines = [
            texts.fill(heading, date=f"{self.today:%d/%m/%Y}"),
            texts.fill(texts.enrichment_company, company=reading.company.id, title=title),
            *([*found, ""] if found else []),
            *body,
            "",
            texts.fill(texts.enrichment_footer),
        ]
        try:
            await post_note(self.queue, reading.company, self.validator, lines)
        except NOTE_ERRORS:
            await asyncio.to_thread(self.snapshots.release, reading.ref, reading.tracked, previous)
            self.done.failed.append(reading.ref.key)
            return
        (self.done.first if previous is None else self.done.changed).append(reading.ref.key)
        journal.record(
            "enrichment.noted",
            subject=reading.ref.key,
            company=reading.company.key,
            kind="first" if previous is None else "changed",
            changes=len(found),
        )


def _linked_company(store: MappingStore, ref: Ref) -> Ref | None:
    links = store.links_of(ref)
    return next((link.boond for link in links if link.boond.kind == "company"), None)


async def _scope(queue: BoondReviewQueue, settings: Settings) -> frozenset[Ref] | None:
    """Boond companies in scope with a scope flag (``Settings.accounts_flag``); none: all."""
    if not settings.accounts_flag:
        return None
    flag = await flag_id(queue.client, settings.accounts_flag)
    return frozenset(await flagged_companies(queue.client, flag))


def _in_scope(company: Ref, scope: frozenset[Ref] | None) -> bool:
    return scope is None or company in scope


async def _account_company(tracker: _Tracker, account: CustomerAccount, prefix: str) -> Ref | None:
    """Boond company of an account: by its partner identifier, else by a written link."""
    company = account.boond_company(prefix)
    if company is not None:
        return company
    return await asyncio.to_thread(_linked_company, tracker.store, account.ref)


def _promise(account: CustomerAccount, texts: Texts) -> list[str]:
    if not account.promising:
        return []
    reasons = ", ".join(account.enrichment.reasons())
    return [texts.fill(texts.enrichment_promising, reasons=reasons)]


def _cosell_lines(cosell: Cosell, texts: Texts) -> list[str]:
    """Opportunities and leads under way, then what to do next."""
    found = [
        (texts.summary_opportunities, ", ".join(cosell.opportunities)),
        (texts.summary_leads, ", ".join(cosell.leads)),
    ]
    lines = [texts.fill(template, value=value) for template, value in found if value]
    if cosell.next_action:
        lines += ["", texts.fill(texts.summary_next, action=cosell.next_action)]
    return lines


async def _account(
    tracker: _Tracker, account: CustomerAccount, company: Ref, previous: Snapshot | None
) -> None:
    """Note an enriched account of ``company`` if its tracked values changed."""
    tracked = account.tracked()
    texts = tracker.queue.texts
    body = account.lines()[1:] + _promise(account, texts)
    if tracker.cosell is not None:
        cosell = tracker.cosell.get(company, Cosell())
        if cosell.opportunities:  # left out when empty: nothing changes for past snapshots
            tracked["opportunities"] = sorted(cosell.opportunities)
        scores = account.enrichment.solution_score or account.enrichment.marketplace_score
        body = [
            texts.fill(texts.summary_known, value=account.company),
            *body,
            *([texts.fill(texts.summary_scores)] if scores else []),
            *_cosell_lines(cosell, texts),
        ]
    if tracker.unchanged(previous, tracked) or tracker.done.more:
        return
    await tracker.note(
        Reading(account.ref, company, tracked, account.version),
        texts.fill(texts.enrichment_account, account=account.ref.id),
        body,
        previous,
    )


async def _accounts(
    tracker: _Tracker,
    reader: PartnerCentralReader,
    settings: Settings,
    scope: frozenset[Ref] | None,
    known: Mapping[Ref, Snapshot],
) -> None:
    by_company: dict[Ref, list[CustomerAccount]] = {}
    for summary in await asyncio.to_thread(reader.list_customer_accounts):
        account = CustomerAccount.from_payload(summary)
        company = await _account_company(tracker, account, settings.account_prefix)
        if company is None or not _in_scope(company, scope):
            tracker.done.unlinked += 1
        else:
            by_company.setdefault(company, []).append(account)
    for company, accounts in by_company.items():
        # One summary per company: the account already told, else the one AWS recognized.
        account = min(accounts, key=lambda a: (a.ref not in known, not a.enriched, a.ref.id))
        tracker.done.secondary += len(accounts) - 1
        previous = known.get(account.ref)
        if account.status == EnrichmentStatus.PENDING:
            tracker.done.pending += 1
        elif previous is None and not account.enriched:
            tracker.done.unknown += 1  # listed in the account map, not on the customer
        else:
            await _account(tracker, account, company, previous)


async def _lead(
    tracker: _Tracker, reader: PartnerCentralReader, read: Reading, previous: Snapshot | None
) -> None:
    """Record, then note, the enrichment of a lead read again (``read`` without values)."""
    details = Lead.from_engagement(await asyncio.to_thread(reader.get_lead, read.ref.id))
    reading = replace(read, tracked=lead_tracked(details.enrichment))
    if previous is None:
        # The note posted when the lead was written to Boond already holds it.
        claim = tracker.snapshots.claim
        if await asyncio.to_thread(claim, reading, None, noted=False):
            tracker.done.recorded += 1
    elif tracker.unchanged(previous, reading.tracked):
        await asyncio.to_thread(tracker.snapshots.seen, reading.ref, reading.version)
    elif not tracker.done.more:
        texts = tracker.queue.texts
        title = texts.fill(texts.enrichment_lead, lead=reading.ref.id)
        await tracker.note(reading, title, details.enrichment.lines(), previous)


async def _leads(
    tracker: _Tracker,
    reader: PartnerCentralReader,
    scope: frozenset[Ref] | None,
    known: Mapping[Ref, Snapshot],
) -> None:
    for summary in await asyncio.to_thread(reader.list_leads):
        lead = partner_central("lead", str(summary["Id"]))
        company = await asyncio.to_thread(_linked_company, tracker.store, lead)
        version, previous = version_of(summary), known.get(lead)
        if company is None or not _in_scope(company, scope):
            continue
        if previous is None or previous.version < version:
            await _lead(tracker, reader, Reading(lead, company, {}, version), previous)


READ_ERRORS = (BotoCoreError, ClientError, MCPError, BoondReadError)
"""Read failures (Partner Central, Boond, table): the run goes on without the notes."""


async def note_enrichment(
    store: MappingStore,
    queue: BoondReviewQueue,
    reader: PartnerCentralReader,
    settings: Settings,
    validator: Ref | None,
) -> EnrichmentNotes:
    """Note in Boond the AWS enrichment of the customer accounts and leads, and its changes.

    At most ``Settings.enrichment_notes_per_run`` notes; the next run posts the others.
    """
    sources = Sources(queue.client, reader, store)
    return await _notes(sources, queue, settings, validator, None)


async def summarize_customers(
    sources: Sources,
    queue: BoondReviewQueue,
    settings: Settings,
    validator: Ref | None,
    cosell: Mapping[Ref, Cosell],
) -> EnrichmentNotes:
    """``note_enrichment``, with the note of an account made the summary of its customer.

    ``cosell`` (``account_map.cosell_by_company``) adds the opportunities, the leads and the
    next step to what AWS knows.
    """
    return await _notes(sources, queue, settings, validator, cosell)


async def _notes(
    sources: Sources,
    queue: BoondReviewQueue,
    settings: Settings,
    validator: Ref | None,
    cosell: Mapping[Ref, Cosell] | None,
) -> EnrichmentNotes:
    store, reader = sources.store, sources.partner_central
    snapshots = EnrichmentSnapshots(store.table)
    most = settings.enrichment_notes_per_run
    tracker = _Tracker(snapshots, store, queue, validator, most, cosell)
    scope = await _scope(queue, settings)
    known = await asyncio.to_thread(snapshots.all)
    await _accounts(tracker, reader, settings, scope, known)
    await _leads(tracker, reader, scope, known)
    return tracker.done


@dataclass(frozen=True)
class EnrichmentChange:
    """A note posted recently, for the account map and the Monday digest."""

    company: Ref
    subject: Ref
    on: str
    """Date of the note (ISO 8601)."""
    lines: tuple[str, ...]

    @property
    def what(self) -> str:
        kinds = {"account": "compte client", "opportunity": "piste Boond"}
        return f"{kinds.get(self.subject.kind, 'lead')} {self.subject.id}"


def recent_changes(store: MappingStore, since: date) -> list[EnrichmentChange]:
    """Enrichment notes posted since ``since`` (first enrichments and changes)."""
    snapshots = EnrichmentSnapshots(store.table).recent_changes(since.isoformat())
    return [
        EnrichmentChange(
            company=snapshot.company,
            subject=snapshot.ref,
            on=snapshot.changed_at or "",
            lines=tuple(snapshot.change_lines),
        )
        for snapshot in snapshots
    ]
