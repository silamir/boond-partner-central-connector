"""Customer accounts aligned with Boond, with no human validation.

With ``Settings.push_automatic``, the partner has decided once, for all its customers, that no
human validation is asked for: each run creates the missing customer accounts and carries over
what changed in Boond. Only customer accounts work this way; leads and opportunities keep their
two validations. Without it, companies go by batch (``account_batches``, ``account_push``).

``sync_accounts`` carries out the plan of ``account_plan``: at most
``Settings.push_creations_per_run`` creations per run, then a report in Boond. A creation is
recorded in the table before it is made, with an idempotency token: an interrupted run is resumed
without creating an account twice. Nothing is ever deleted.
"""

import asyncio
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from botocore.exceptions import ClientError

from boond_partner_central import journal
from boond_partner_central.account_batches import SOURCE_CHANGED, AccountPayload
from boond_partner_central.account_plan import (
    FIELD_LABELS,
    SYNCED,
    AccountPlan,
    AccountUpdate,
    fingerprints,
    plan_accounts,
    seen_values,
)
from boond_partner_central.account_push import WRITE_ERRORS, CustomerAccountWriter
from boond_partner_central.mappings import (
    PARTITION_KEY,
    SORT_KEY,
    Action,
    MappingStore,
    Ref,
    State,
    Subject,
    TransitionRefused,
    partner_central,
)
from boond_partner_central.partner_central_reader import PartnerCentralReader
from boond_partner_central.review_queue import Anchor, BoondReviewQueue
from boond_partner_central.settings import Settings

POLICY: Final = "policy:automatic-accounts"
"""Author of the validation in the table: the partner's decision, not a person."""
REFUSALS: Final = frozenset({"ValidationException", "ConflictException"})
"""Partner Central errors about one company; any other one stops the writes of the run."""
WRITE_INTERVAL: Final = 1.0
"""Seconds between two writes. Partner Central takes 2 creations and 2 updates per second at
most, and its documentation says 1 write per second."""
MAX_REPORTED: Final = 40
"""Lines of each kind in the Boond report."""


def _record(store: MappingStore, account: Ref, payload: AccountPayload) -> None:
    store.table.put_item(
        Item={
            PARTITION_KEY: account.key,
            SORT_KEY: SYNCED,
            "company": payload.company.key,
            "seen": fingerprints(payload),
        }
    )


def _record_refusal(
    store: MappingStore, update: AccountUpdate, code: str, before: Mapping[str, Any] | None
) -> None:
    """Keep the values seen before: the change is sent again once Boond changes."""
    store.table.put_item(
        Item={
            PARTITION_KEY: update.account.key,
            SORT_KEY: SYNCED,
            "company": update.payload.company.key,
            "seen": dict((before or {}).get("seen") or {}),
            "refused": update.payload.version,
            "code": code,
        }
    )


@dataclass
class AccountSync:
    """What a run did."""

    created: list[tuple[AccountPayload, Ref]] = field(default_factory=list)
    updated: list[AccountUpdate] = field(default_factory=list)
    refused: list[tuple[AccountPayload, str]] = field(default_factory=list)
    """Companies Partner Central refused, with the error code."""
    waiting: int = 0
    """Creations left for the next run."""
    stopped: str | None = None
    """Partner Central error that stopped the writes of this run."""
    issues: dict[str, int] = field(default_factory=dict)
    reported: bool = False


def _approve(store: MappingStore, payload: AccountPayload) -> bool:
    """Record the creation before it is made; ``False`` if another decision forbids it."""
    subject = Subject(payload.company, Action.ACCOUNT_TO_PC)
    current = store.get(subject)
    if current is not None and current.state is State.VALIDATED and current.review is None:
        if current.version == payload.version:
            return True  # interrupted before its write: same token, created only once
        store.mark_error(subject, current.version, SOURCE_CHANGED)
    store.propose(subject, payload.version)
    try:
        store.validate(subject, payload.version, POLICY)
    except TransitionRefused:
        return False
    return True


@dataclass
class _Run:
    store: MappingStore
    writer: CustomerAccountWriter
    done: AccountSync = field(default_factory=AccountSync)
    _next_write: float = 0.0

    def _pace(self) -> None:
        """Wait for the rate Partner Central accepts, before each write."""
        time.sleep(max(0.0, self._next_write - time.monotonic()))
        self._next_write = time.monotonic() + WRITE_INTERVAL

    def _error(self, error: ClientError) -> str | None:
        """Code of an error about one company; ``None`` when the run must stop writing."""
        code = str(error.response["Error"]["Code"])
        if code in REFUSALS:
            return code
        self.done.stopped = code
        return None

    def create(self, payload: AccountPayload) -> None:
        if not _approve(self.store, payload):
            return
        subject = Subject(payload.company, Action.ACCOUNT_TO_PC)
        self._pace()
        try:
            created = self.writer.create(payload)
        except ClientError as error:
            code = self._error(error)
            if code is not None:
                self.store.mark_error(subject, payload.version, code)
                self.done.refused.append((payload, code))
            return
        account = partner_central("account", created)
        self.store.mark_written(subject, payload.version, account)
        _record(self.store, account, payload)
        self.done.created.append((payload, account))

    def update(self, update: AccountUpdate, before: Mapping[str, Any] | None) -> None:
        payload = update.payload
        values = {name: getattr(payload, name) for name in update.fields}
        self._pace()
        try:
            written = self.writer.update(update.account, values)
        except ClientError as error:
            code = self._error(error)
            if code is not None:
                _record_refusal(self.store, update, code, before)
                self.done.refused.append((payload, code))
            return
        if written:
            _record(self.store, update.account, payload)
            self.done.updated.append(update)
            journal.record(
                "account.updated",
                subject=update.account.key,
                company=payload.company.key,
                fields=list(update.fields),
            )

    def carry_out(self, plan: AccountPlan, limit: int) -> None:
        records = seen_values(self.store)
        for account, payload in plan.seen:
            _record(self.store, account, payload)
        for update in plan.update:
            if self.done.stopped is None:
                self.update(update, records.get(update.account))
        tried = 0
        for payload in plan.create[:limit]:
            if self.done.stopped is not None:
                break
            tried += 1
            self.create(payload)
        # A creation stopped by Partner Central is tried again by the next run.
        self.done.waiting = len(plan.create) - tried + (1 if self.done.stopped and tried else 0)


def _capped(lines: list[str], more: str) -> list[str]:
    rest = len(lines) - MAX_REPORTED
    return [*lines[:MAX_REPORTED], *([more.format(count=rest)] if rest > 0 else [])]


def report_lines(done: AccountSync, queue: BoondReviewQueue, catalog: str) -> list[str]:
    texts = queue.texts
    created = [
        texts.fill(texts.batch_created, company=payload.company.id, account=account.id)
        for payload, account in done.created
    ]
    updated = [
        texts.fill(
            texts.sync_updated,
            company=update.payload.company.id,
            fields=", ".join(FIELD_LABELS[name] for name in update.fields),
            account=update.account.id,
        )
        for update in done.updated
    ]
    refused = [
        texts.fill(texts.batch_failed, company=payload.company.id, code=code)
        for payload, code in done.refused
    ]
    counts = texts.fill(
        texts.sync_counts,
        created=len(created),
        updated=len(updated),
        rejected=len(refused),
        waiting=done.waiting,
        issues=sum(done.issues.values()),
    )
    more = texts.fill(texts.sync_more, count="{count}")
    return [
        texts.fill(texts.sync_heading),
        texts.fill(texts.sync_report, catalog=catalog),
        counts,
        "",
        *_capped(created, more),
        *_capped(updated, more),
        *_capped(refused, more),
        "",
        texts.fill(texts.sync_footer),
    ]


@dataclass(frozen=True)
class AccountDesk:
    """Where the accounts are read, written and reported."""

    store: MappingStore
    queue: BoondReviewQueue
    reader: PartnerCentralReader
    writer: CustomerAccountWriter
    validator: Ref | None
    """Boond resource that receives the report."""


async def sync_accounts(
    desk: AccountDesk, settings: Settings, *, limit: int | None = None
) -> AccountSync:
    """Create and update the customer accounts, with no human validation, and report in Boond.

    ``limit`` lowers ``Settings.push_creations_per_run`` for one run.
    """
    if not settings.push_automatic:
        raise ValueError("automatic customer accounts are off (Settings.push_automatic)")
    plan = await plan_accounts(desk.store, desk.queue.client, desk.reader, settings)
    run = _Run(desk.store, desk.writer)
    run.done.issues = plan.issue_counts()
    most = settings.push_creations_per_run
    await asyncio.to_thread(run.carry_out, plan, most if limit is None else min(limit, most))
    done = run.done
    if desk.validator is not None and (done.created or done.updated or done.refused):
        lines = report_lines(done, desk.queue, desk.writer.catalog)
        try:
            await desk.queue.post_report(Anchor(desk.validator), lines)
            done.reported = True
        except WRITE_ERRORS:
            pass  # the accounts stay created: the run log counts them
    return done
