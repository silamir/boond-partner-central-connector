"""Automatic mapping of Boond companies to Partner Central customer accounts.

With ``Settings.push_automatic``, the partner has decided once, for all its customers, that no
human validation is asked for: each run creates the missing customer accounts and carries over
what changed in Boond. Only customer accounts work this way; leads and opportunities keep their
two validations. Without it, companies go by batch (``account_batches``, ``account_push``).

**Plan, then write.** ``plan_accounts`` reads the Boond companies in the states of
``Settings.push_company_states`` (within the scope flag) and every customer account, and
decides what to do; it writes nothing, so it also serves a dry run and the account map.
``sync_accounts`` carries the plan out.

**Creation.** A company that no account names gets one, at most
``Settings.push_creations_per_run`` per run. Partner Central offers a partner no safe way to undo
a creation, so a likely duplicate is held back and listed: a company with the same name or
website domain as another candidate or as an existing account.

**Update.** Boond is the reference for the name, the website and the country. The table keeps a
fingerprint of each value last seen in Boond, never the value: a value that changes in Boond
since is sent. The first time an account is seen, only the values that Partner Central lacks are
sent; a value that already differs is listed, not overwritten.

**Nothing is deleted.** A company that left the scope is listed, and keeps its account.
"""

import asyncio
import hashlib
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from boond_partner_central import journal
from boond_partner_central.account_batches import (
    SOURCE_CHANGED,
    AccountPayload,
    company_rows,
    known,
)
from boond_partner_central.account_push import WRITE_ERRORS, CustomerAccountWriter
from boond_partner_central.ace_draft import country_code
from boond_partner_central.boond_records import flag_id
from boond_partner_central.customer_accounts import CustomerAccount, EnrichmentStatus
from boond_partner_central.mappings import (
    BY_PARTNER_CENTRAL_INDEX,
    PARTITION_KEY,
    SORT_KEY,
    Action,
    MappingStore,
    Proposal,
    Ref,
    State,
    Subject,
    TransitionRefused,
    boond,
    partner_central,
)
from boond_partner_central.matching import CompanyFacts, normalize_name, registrable_domain
from boond_partner_central.partner_central_reader import PartnerCentralReader
from boond_partner_central.review_queue import Anchor, BoondReviewQueue, ToolCaller
from boond_partner_central.settings import Settings

POLICY: Final = "policy:automatic-accounts"
"""Author of the validation in the table: the partner's decision, not a person."""
SYNCED: Final = "account_sync"
"""Sort key of the Boond values last seen for a customer account."""
PAGE_SIZE: Final = 200
"""Companies per page: under the Boond server's 50,000-character limit with three fields."""
REFUSALS: Final = frozenset({"ValidationException", "ConflictException"})
"""Partner Central errors about one company; any other one stops the writes of the run."""
MAX_REPORTED: Final = 40
"""Lines of each kind in the Boond report."""

_ROW: Final = re.compile(
    r"^\[#(\d+)\] \| name: (.*?)(?: \| website: (.*?))?(?: \| country: (.*))?$", re.MULTILINE
)


class IssueKind(StrEnum):
    SAME_COMPANY = "same_company"
    AWS_DUPLICATE = "aws_duplicate"
    AWS_UNKNOWN = "aws_unknown"
    DIFFERENT = "different"
    OUT_OF_SCOPE = "out_of_scope"
    REFUSED = "refused"


ISSUE_LABELS: Final[Mapping[IssueKind, str]] = {
    IssueKind.SAME_COMPANY: "Doublon probable, compte non créé",
    IssueKind.AWS_DUPLICATE: "Doublon d'un autre compte client",
    IssueKind.AWS_UNKNOWN: "Client inconnu d'AWS",
    IssueKind.DIFFERENT: "Valeurs différentes entre Boond et AWS",
    IssueKind.OUT_OF_SCOPE: "Société hors du périmètre",
    IssueKind.REFUSED: "Écriture refusée par Partner Central",
}
FIELD_LABELS: Final = {"name": "nom", "website": "site web", "country": "pays"}


@dataclass(frozen=True)
class AccountIssue:
    """A company or an account that a person has to look at."""

    kind: IssueKind
    company: Ref | None
    name: str
    action: str
    """What is expected, in French."""
    account: Ref | None = None


@dataclass(frozen=True)
class AccountUpdate:
    """Values of Boond to carry over to an existing customer account."""

    account: Ref
    payload: AccountPayload
    fields: tuple[str, ...]
    """Among ``name``, ``website`` and ``country``."""


@dataclass
class AccountPlan:
    create: list[AccountPayload] = field(default_factory=list)
    update: list[AccountUpdate] = field(default_factory=list)
    seen: list[tuple[Ref, AccountPayload]] = field(default_factory=list)
    """Accounts whose Boond values are new to the table, with nothing to send."""
    issues: list[AccountIssue] = field(default_factory=list)
    companies: int = 0
    """Boond companies in scope."""

    def issue_counts(self) -> dict[str, int]:
        found = {kind.value: 0 for kind in IssueKind}
        for issue in self.issues:
            found[issue.kind.value] += 1
        return {kind: count for kind, count in found.items() if count}


def _value(text: str | None) -> str:
    return "" if text is None or text == "null" else text.strip()


async def company_values(
    client: ToolCaller, states: Iterable[int], flag: int | None
) -> dict[Ref, CompanyFacts]:
    """Name, website and country of the companies in ``states``, read by page."""
    pages = await company_rows(client, states, flag, ["name", "website", "country"], PAGE_SIZE)
    return {
        boond("company", ident): CompanyFacts(
            _value(name), _value(website), country=country_code(_value(country)) or ""
        )
        for text in pages
        for ident, name, website, country in _ROW.findall(text)
    }


# ---- Values last seen in Boond ----


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def _fingerprints(payload: AccountPayload) -> dict[str, str]:
    return {name: _hash(getattr(payload, name)) for name in FIELD_LABELS}


def seen_values(store: MappingStore) -> dict[Ref, dict[str, Any]]:
    """Fingerprints recorded for each account, and the version Partner Central refused."""
    kwargs: dict[str, Any] = {
        "IndexName": BY_PARTNER_CENTRAL_INDEX,
        "KeyConditionExpression": Key(SORT_KEY).eq(SYNCED),
    }
    found: dict[Ref, dict[str, Any]] = {}
    while True:
        page = store.table.query(**kwargs)
        found.update((Ref.parse(str(i[PARTITION_KEY])), dict(i)) for i in page["Items"])
        if "LastEvaluatedKey" not in page:
            return found
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _record(store: MappingStore, account: Ref, payload: AccountPayload) -> None:
    store.table.put_item(
        Item={
            PARTITION_KEY: account.key,
            SORT_KEY: SYNCED,
            "company": payload.company.key,
            "seen": _fingerprints(payload),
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


# ---- Plan ----


def _same(name: str, payload: AccountPayload, account: CustomerAccount) -> bool:
    """Boond and Partner Central agree on ``name``, whatever the spelling."""
    if name == "name":
        return normalize_name(payload.name) == normalize_name(account.company)
    if name == "website":
        ours, theirs = payload.website, account.website or account.domain
        return registrable_domain(ours) == registrable_domain(theirs)
    return payload.country == account.country


def _held(name: str, account: CustomerAccount) -> bool:
    values = {
        "name": account.company,
        "website": account.website or account.domain,
        "country": account.country,
    }
    return bool(values[name])


def _compare(
    plan: AccountPlan,
    payload: AccountPayload,
    account: CustomerAccount,
    record: Mapping[str, Any] | None,
) -> None:
    """What to do about an account whose company is in scope."""
    now = _fingerprints(payload)
    before = (record or {}).get("seen") or {}
    apart = [n for n in FIELD_LABELS if getattr(payload, n) and not _same(n, payload, account)]
    send = [n for n in apart if (before[n] != now[n] if n in before else not _held(n, account))]
    refused = send and (record or {}).get("refused") == payload.version
    if refused:
        code = str((record or {}).get("code"))
        plan.issues.append(
            AccountIssue(
                IssueKind.REFUSED,
                payload.company,
                payload.name,
                f"Corriger la société dans Boond, ou le compte dans Partner Central ({code})",
                account.ref,
            )
        )
    elif send:
        plan.update.append(AccountUpdate(account.ref, payload, tuple(send)))
    elif before != now:
        plan.seen.append((account.ref, payload))
    differing = [FIELD_LABELS[n] for n in apart if n not in send]
    if differing:
        plan.issues.append(
            AccountIssue(
                IssueKind.DIFFERENT,
                payload.company,
                payload.name,
                f"Vérifier et corriger d'un côté ou de l'autre : {', '.join(differing)}",
                account.ref,
            )
        )


def _account_issue(account: CustomerAccount, company: Ref | None) -> AccountIssue | None:
    """What AWS says about an account."""
    if account.status == EnrichmentStatus.ACTION_REQUIRED:
        other = f" avec {account.duplicate_of}" if account.duplicate_of else ""
        kind, action = IssueKind.AWS_DUPLICATE, f"Fusionner dans Partner Central{other}"
    elif account.status == EnrichmentStatus.NO_MATCH_FOUND:
        kind = IssueKind.AWS_UNKNOWN
        missing = [
            label
            for name, label in (("website", "le site web"), ("country", "le pays"))
            if not _held(name, account)
        ]
        action = (
            f"Compléter {' et '.join(missing)} dans Boond"
            if missing
            else "Vérifier le nom et le site web dans Boond"
        )
    else:
        return None
    return AccountIssue(kind, company, account.company, action, account.ref)


def _keys(name: str, facts: CompanyFacts) -> list[str]:
    """What tells that two records are the same company: its name, its website domains."""
    normalized = normalize_name(name)
    named = [f"name {normalized}"] if normalized else []
    return [*named, *(f"domain {domain}" for domain in facts.domains)]


def _payload_keys(payload: AccountPayload) -> list[str]:
    return _keys(payload.name, CompanyFacts(payload.name, payload.website))


def split_duplicates(
    candidates: Sequence[AccountPayload], accounts: Iterable[CustomerAccount]
) -> tuple[list[AccountPayload], list[AccountIssue]]:
    """The companies to create, and those that look like another one, held back."""
    twins: dict[str, set[str]] = defaultdict(set)
    for account in accounts:
        for key in _keys(account.company, account.facts):
            twins[key].add(f"compte client {account.ref.id}")
    for payload in candidates:
        for key in _payload_keys(payload):
            twins[key].add(f"société Boond {payload.company.id}")
    kept, issues = [], []
    for payload in candidates:
        own = f"société Boond {payload.company.id}"
        others = sorted({t for key in _payload_keys(payload) for t in twins[key]} - {own})
        if not others:
            kept.append(payload)
            continue
        more = f" et {len(others) - 3} autres" if len(others) > 3 else ""
        action = (
            f"Même nom ou même site que {', '.join(others[:3])}{more} : fusionner les fiches, "
            "ou créer le compte dans Partner Central si ce sont deux clients"
        )
        issues.append(AccountIssue(IssueKind.SAME_COMPANY, payload.company, payload.name, action))
    return kept, issues


def _pushes(store: MappingStore) -> dict[Ref, Proposal]:
    """Creations left unfinished or refused by Partner Central, by company."""
    return {
        proposal.source: proposal
        for state in (State.VALIDATED, State.ERROR)
        for proposal in store.in_state(state)
        if proposal.subject.action is Action.ACCOUNT_TO_PC and proposal.review is None
    }


def _candidates(
    plan: AccountPlan,
    payloads: Mapping[Ref, AccountPayload],
    excluded: frozenset[Ref],
    pushes: Mapping[Ref, Proposal],
) -> list[AccountPayload]:
    """Companies without an account, and not already refused with the same values."""
    found = []
    for company, payload in payloads.items():
        push = pushes.get(company)
        if push is None:
            if company not in excluded:
                found.append(payload)
        elif push.state is State.ERROR and push.version == payload.version:
            plan.issues.append(
                AccountIssue(
                    IssueKind.REFUSED,
                    company,
                    payload.name,
                    f"Corriger la société dans Boond ({push.error_code})",
                )
            )
        else:
            found.append(payload)
    return found


async def plan_accounts(
    store: MappingStore, client: ToolCaller, reader: PartnerCentralReader, settings: Settings
) -> AccountPlan:
    """What to create and update in Partner Central, and what a person has to look at."""
    prefix = settings.account_prefix
    flag = await flag_id(client, settings.accounts_flag) if settings.accounts_flag else None
    facts = await company_values(client, settings.push_company_states, flag)
    summaries = await asyncio.to_thread(reader.list_customer_accounts)
    accounts = [CustomerAccount.from_payload(summary) for summary in summaries]
    found = await asyncio.to_thread(known, store, summaries, prefix)
    pushes = await asyncio.to_thread(_pushes, store)
    seen = await asyncio.to_thread(seen_values, store)
    payloads = {
        company: payload
        for company, values in facts.items()
        if (payload := AccountPayload.of(company, values, prefix)) is not None
    }
    plan = AccountPlan(companies=len(facts))
    named = set()
    for account in accounts:
        company = account.boond_company(prefix)
        issue = _account_issue(account, company)
        if issue is not None:
            plan.issues.append(issue)
        if company is None:
            continue
        named.add(company)
        if company in payloads:
            _compare(plan, payloads[company], account, seen.get(account.ref))
        else:
            plan.issues.append(
                AccountIssue(
                    IssueKind.OUT_OF_SCOPE,
                    company,
                    account.company,
                    "Vérifier que ce compte est toujours utile : rien n'est supprimé",
                    account.ref,
                )
            )
    open_pushes = {company: push for company, push in pushes.items() if company not in named}
    excluded = found.excluded | named
    candidates = _candidates(plan, payloads, excluded, open_pushes)
    plan.create, held = split_duplicates(candidates, accounts)
    plan.issues += held
    return plan


# ---- Writes ----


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


async def sync_accounts(
    store: MappingStore,
    queue: BoondReviewQueue,
    reader: PartnerCentralReader,
    writer: CustomerAccountWriter,
    settings: Settings,
    validator: Ref | None,
    *,
    limit: int | None = None,
) -> AccountSync:
    """Create and update the customer accounts, with no human validation, and report in Boond.

    ``limit`` lowers ``Settings.push_creations_per_run`` for one run.
    """
    if not settings.push_automatic:
        raise ValueError("automatic customer accounts are off (Settings.push_automatic)")
    plan = await plan_accounts(store, queue.client, reader, settings)
    run = _Run(store, writer)
    run.done.issues = plan.issue_counts()
    most = settings.push_creations_per_run
    await asyncio.to_thread(run.carry_out, plan, most if limit is None else min(limit, most))
    done = run.done
    if validator is not None and (done.created or done.updated or done.refused):
        try:
            await queue.post_report(Anchor(validator), report_lines(done, queue, writer.catalog))
            done.reported = True
        except WRITE_ERRORS:
            pass  # the accounts stay created: the run log counts them
    return done
