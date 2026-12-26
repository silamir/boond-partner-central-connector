"""AWS enrichment in Boond, and how it changes over time.

**Customer accounts.** Each run reads every customer account and compares it with what
Boond last received: AWS does not always change the modification date of an account when it
enriches it, so that date cannot say what changed. An account linked to a Boond company, by
its partner identifier (``Settings.account_prefix``) or by a written link, gets a dated note on
that company the first time AWS has matched it: what AWS knows of the customer. Afterwards, a
new dated note is posted only when a tracked value changes (``CustomerAccount.tracked``: AWS
status, account planning, scores, programs, category, segment); it starts with what changed.
An account still ``PENDING`` waits for the next run.

**Leads.** A lead already written to Boond is read again when its modification date in
Partner Central is newer than the last one seen. The first time, its enrichment is only
recorded: the note posted when the lead was written already holds it. Afterwards, a change of
its enrichment gets a dated note on the linked Boond company.

**The table** keeps, per account or lead (``pk`` = its reference, ``sk`` = ``enrichment``),
the tracked values last reported to Boond, the previous ones, the Boond company and the
dates: AWS codes and scores only, never customer data. A note is claimed in the table before
it is posted (conditional write on the previous values): two runs never post the same change
twice. If Boond refuses the note, the claim is undone and the next run tries again.

**No validation**: nothing is written to Partner Central, only notes without a flag in Boond,
like the reports of the other writes. ``MAX_NOTES`` bounds the notes of one run; the next run
posts the others, oldest accounts first.

``recent_changes`` gives the changes of the last days to the account map, and through it to
the Monday digest.
"""

import asyncio
import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any, Final

from boto3.dynamodb.conditions import Key
from botocore.exceptions import BotoCoreError, ClientError
from mcp.shared.exceptions import MCPError

from boond_partner_central import journal
from boond_partner_central.account_sources import flag_id, flagged_companies
from boond_partner_central.boond_records import BoondReadError
from boond_partner_central.customer_accounts import CustomerAccount, EnrichmentStatus, score_label
from boond_partner_central.leads import Enrichment, Lead, version_of
from boond_partner_central.mappings import (
    BY_PARTNER_CENTRAL_INDEX,
    PARTITION_KEY,
    SORT_KEY,
    MappingStore,
    Ref,
    partner_central,
)
from boond_partner_central.partner_central_reader import PartnerCentralReader
from boond_partner_central.review_queue import Anchor, BoondReviewQueue, ReviewError
from boond_partner_central.settings import Settings

if TYPE_CHECKING:
    from types_boto3_dynamodb.service_resource import Table

SNAPSHOT: Final = "enrichment"
"""Sort key of the enrichment last reported in Boond for an account or a lead."""
MAX_NOTES: Final = 100
"""Notes posted in Boond by one run, at most."""

LABELS: Final = {
    "status": "Statut AWS",
    "planning": "Plan de compte avec AWS",
    "solution": "Score de solution",
    "marketplace": "Score Marketplace",
    "readiness": "Maturité du lead",
    "category": "Catégorie de solution",
    "segment": "Segment",
}
"""Tracked values, in the order of the change lines."""

FOOTER: Final = (
    "Note de Boond Co-sell Copilot, sans décision à prendre : rien n'est écrit dans "
    "Partner Central."
)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def fingerprint(tracked: Mapping[str, Any]) -> str:
    """Short fingerprint of the tracked values, to compare them in a condition."""
    text = json.dumps(tracked, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()[:32]


def changes(previous: Mapping[str, Any], current: Mapping[str, Any]) -> list[str]:
    """What changed between two sets of tracked values, for the salesperson."""
    lines = []
    for key, label in LABELS.items():
        before, after = str(previous.get(key) or ""), str(current.get(key) or "")
        if before != after:
            lines.append(f"{label} : {before or '—'} → {after or '—'}")
    old, new = set(previous.get("programs") or []), set(current.get("programs") or [])
    lines += [f"Nouveau programme éligible : {program}" for program in sorted(new - old)]
    lines += [f"N'est plus éligible au programme : {program}" for program in sorted(old - new)]
    return lines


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
class Snapshot:
    """Enrichment last reported in Boond for an account or a lead."""

    ref: Ref
    company: Ref
    tracked: Mapping[str, Any]
    fingerprint: str
    version: str
    """Modification date in Partner Central when it was read."""
    noted_at: str | None
    """Date of the last note; none for a lead recorded without a note."""
    previous: Mapping[str, Any] | None = None
    changed_at: str | None = None
    """Date of the last note: first enrichment or change."""

    @property
    def change_lines(self) -> list[str]:
        if self.previous is None:
            return ["Premier enrichissement AWS"]
        return changes(self.previous, self.tracked)


def _snapshot(item: Mapping[str, Any]) -> Snapshot:
    return Snapshot(
        ref=Ref.parse(item[PARTITION_KEY]),
        company=Ref.parse(item["company"]),
        tracked=item["tracked"],
        fingerprint=item["fingerprint"],
        version=item["version"],
        noted_at=item.get("noted_at"),
        previous=item.get("previous"),
        changed_at=item.get("changed_at"),
    )


class EnrichmentSnapshots:
    """The enrichments last reported in Boond, kept in the links and proposals table."""

    def __init__(self, table: "Table", clock: Callable[[], str] = _now) -> None:
        self._table = table
        self._clock = clock

    def get(self, ref: Ref) -> Snapshot | None:
        key = {PARTITION_KEY: ref.key, SORT_KEY: SNAPSHOT}
        item = self._table.get_item(Key=key, ConsistentRead=True).get("Item")
        return _snapshot(item) if item else None

    def claim(
        self,
        ref: Ref,
        company: Ref,
        tracked: Mapping[str, Any],
        version: str,
        previous: Snapshot | None,
        *,
        noted: bool = True,
    ) -> bool:
        """Record ``tracked`` if the table still holds ``previous``; ``False`` otherwise.

        ``noted``: a note is posted for it (first enrichment or change).
        """
        now = self._clock()
        item: dict[str, Any] = {
            PARTITION_KEY: ref.key,
            SORT_KEY: SNAPSHOT,
            "company": company.key,
            "tracked": dict(tracked),
            "fingerprint": fingerprint(tracked),
            "version": version,
        }
        if noted:
            item |= {"noted_at": now, "changed_at": now}
            if previous is not None:
                item["previous"] = dict(previous.tracked)
        try:
            if previous is None:
                self._table.put_item(Item=item, ConditionExpression="attribute_not_exists(pk)")
            else:
                self._table.put_item(
                    Item=item,
                    ConditionExpression="fingerprint = :before",
                    ExpressionAttributeValues={":before": previous.fingerprint},
                )
        except ClientError as error:
            if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise
        return True

    def release(self, ref: Ref, claimed: Mapping[str, Any], previous: Snapshot | None) -> None:
        """Undo a claim whose note could not be posted: the next run tries again."""
        values = {":claimed": fingerprint(claimed)}
        if previous is None:
            self._table.delete_item(
                Key={PARTITION_KEY: ref.key, SORT_KEY: SNAPSHOT},
                ConditionExpression="fingerprint = :claimed",
                ExpressionAttributeValues=values,
            )
            return
        item: dict[str, Any] = {
            PARTITION_KEY: ref.key,
            SORT_KEY: SNAPSHOT,
            "company": previous.company.key,
            "tracked": dict(previous.tracked),
            "fingerprint": previous.fingerprint,
            "version": previous.version,
        }
        optional = {
            "noted_at": previous.noted_at,
            "changed_at": previous.changed_at,
            "previous": dict(previous.previous) if previous.previous is not None else None,
        }
        item |= {name: value for name, value in optional.items() if value is not None}
        self._table.put_item(
            Item=item,
            ConditionExpression="fingerprint = :claimed",
            ExpressionAttributeValues=values,
        )

    def seen(self, ref: Ref, version: str) -> None:
        """Note that ``version`` was read, with no change to report."""
        self._table.update_item(
            Key={PARTITION_KEY: ref.key, SORT_KEY: SNAPSHOT},
            UpdateExpression="SET version = :version",
            ConditionExpression="attribute_exists(pk)",
            ExpressionAttributeValues={":version": version},
        )

    def all(self) -> dict[Ref, Snapshot]:
        """Every enrichment last reported in Boond, read once per run (``by-partner-central``).

        The index may lag a few seconds behind the table: a claim on a stale value fails, and
        the next run tries again.
        """
        kwargs: dict[str, Any] = {
            "IndexName": BY_PARTNER_CENTRAL_INDEX,
            "KeyConditionExpression": Key(SORT_KEY).eq(SNAPSHOT),
        }
        found: dict[Ref, Snapshot] = {}
        while True:
            page = self._table.query(**kwargs)
            found.update((s.ref, s) for s in map(_snapshot, page["Items"]))
            if "LastEvaluatedKey" not in page:
                return found
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def recent_changes(self, since: str) -> list[Snapshot]:
        """Notes posted since ``since`` (ISO 8601), most recent first."""
        found = [s for s in self.all().values() if (s.changed_at or "") >= since]
        return sorted(found, key=lambda snapshot: snapshot.changed_at or "", reverse=True)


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
    failed: list[str] = field(default_factory=list)
    """Notes refused by Boond: tried again by the next run."""
    more: bool = False
    """``MAX_NOTES`` reached: the next run goes on."""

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


@dataclass
class _Tracker:
    snapshots: EnrichmentSnapshots
    store: MappingStore
    queue: BoondReviewQueue
    validator: Ref | None
    today: date
    max_notes: int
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

    async def note(
        self,
        ref: Ref,
        company: Ref,
        tracked: Mapping[str, Any],
        version: str,
        title: str,
        body: list[str],
        previous: Snapshot | None,
    ) -> None:
        """Post a dated note: first enrichment, or change since ``previous``."""
        claimed = await asyncio.to_thread(
            self.snapshots.claim, ref, company, tracked, version, previous
        )
        if not claimed:
            self.done.unchanged += 1  # another run has just noted it
            return
        found = [] if previous is None else changes(previous.tracked, tracked)
        kind = "first" if previous is None else "changed"
        heading = "évolution de l'enrichissement AWS" if previous else "enrichissement AWS"
        lines = [
            f"Co-sell AWS · {heading} au {self.today:%d/%m/%Y}",
            f"Société Boond {company.id} · {title}.",
            *([*found, ""] if found else []),
            *body,
            "",
            FOOTER,
        ]
        try:
            await post_note(self.queue, company, self.validator, lines)
        except NOTE_ERRORS:
            await asyncio.to_thread(self.snapshots.release, ref, tracked, previous)
            self.done.failed.append(ref.key)
            return
        (self.done.first if previous is None else self.done.changed).append(ref.key)
        journal.record(
            "enrichment.noted",
            subject=ref.key,
            company=company.key,
            kind=kind,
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


async def _accounts(
    tracker: _Tracker,
    reader: PartnerCentralReader,
    settings: Settings,
    scope: frozenset[Ref] | None,
    known: Mapping[Ref, Snapshot],
) -> None:
    for summary in await asyncio.to_thread(reader.list_customer_accounts):
        account = CustomerAccount.from_payload(summary)
        company = account.boond_company(settings.account_prefix)
        if company is None:
            company = await asyncio.to_thread(_linked_company, tracker.store, account.ref)
        if company is None or not _in_scope(company, scope):
            tracker.done.unlinked += 1
            continue
        if account.status == EnrichmentStatus.PENDING:
            tracker.done.pending += 1
            continue
        tracked, previous = account.tracked(), known.get(account.ref)
        if tracker.unchanged(previous, tracked):
            continue
        if tracker.done.more:
            return
        await tracker.note(
            account.ref,
            company,
            tracked,
            account.version,
            f"compte client Partner Central {account.ref.id}",
            account.lines()[1:] + _promise(account),
            previous,
        )


def _promise(account: CustomerAccount) -> list[str]:
    if not account.promising:
        return []
    reasons = ", ".join(account.enrichment.reasons())
    return [f"AWS juge ce compte prometteur ({reasons}) : une piste de co-sell à ouvrir."]


async def _leads(
    tracker: _Tracker,
    reader: PartnerCentralReader,
    scope: frozenset[Ref] | None,
    known: Mapping[Ref, Snapshot],
) -> None:
    for summary in await asyncio.to_thread(reader.list_leads):
        lead = partner_central("lead", str(summary["Id"]))
        company = await asyncio.to_thread(_linked_company, tracker.store, lead)
        if company is None or not _in_scope(company, scope):
            continue
        version, previous = version_of(summary), known.get(lead)
        if previous is not None and previous.version >= version:
            continue
        details = Lead.from_engagement(await asyncio.to_thread(reader.get_lead, lead.id))
        tracked = lead_tracked(details.enrichment)
        if previous is None:
            # The note posted when the lead was written to Boond already holds it.
            claim = tracker.snapshots.claim
            if await asyncio.to_thread(claim, lead, company, tracked, version, None, noted=False):
                tracker.done.recorded += 1
            continue
        if tracker.unchanged(previous, tracked):
            await asyncio.to_thread(tracker.snapshots.seen, lead, version)
            continue
        if tracker.done.more:
            return
        await tracker.note(
            lead,
            company,
            tracked,
            version,
            f"lead Partner Central {lead.id}",
            details.enrichment.lines(),
            previous,
        )


READ_ERRORS = (BotoCoreError, ClientError, MCPError, BoondReadError)
"""Read failures (Partner Central, Boond, table): the run goes on without the notes."""


async def note_enrichment(
    store: MappingStore,
    queue: BoondReviewQueue,
    reader: PartnerCentralReader,
    settings: Settings,
    validator: Ref | None,
    today: date,
    *,
    max_notes: int = MAX_NOTES,
) -> EnrichmentNotes:
    """Note in Boond the AWS enrichment of the customer accounts and leads, and its changes."""
    tracker = _Tracker(EnrichmentSnapshots(store.table), store, queue, validator, today, max_notes)
    scope = await _scope(queue, settings)
    known = await asyncio.to_thread(tracker.snapshots.all)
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
        kind = "compte client" if self.subject.kind == "account" else "lead"
        return f"{kind} {self.subject.id}"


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
