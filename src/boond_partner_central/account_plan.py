"""What the automatic mapping of customer accounts has to do, without writing anything.

``plan_accounts`` reads the Boond companies in the states of ``Settings.push_company_states``
(within the scope flag) and every customer account, then sorts them: accounts to create, values
to carry over, and what a person has to look at (``AccountIssue``). It serves the writes
(``account_sync``), a dry run and the account map.

**Creation.** Partner Central offers a partner no safe way to undo a creation, so a likely
duplicate is held back and listed: a company with the same name or website domain as another
candidate or as an existing account.

**Update.** Boond is the reference for the name, the website and the country. The table keeps a
fingerprint of each value last seen in Boond, never the value: a value that changes in Boond
since is sent. The first time an account is seen, only the values that Partner Central lacks are
sent; a value that already differs is listed, not overwritten.
"""

import asyncio
import hashlib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from boto3.dynamodb.conditions import Key

from boond_partner_central.account_batches import (
    AccountPayload,
    company_rows,
    known,
)
from boond_partner_central.account_issues import (
    AccountIssue,
    IssueKind,
    aws_issue,
    held,
    split_duplicates,
)
from boond_partner_central.ace_draft import country_code
from boond_partner_central.boond_records import flag_id
from boond_partner_central.customer_accounts import CustomerAccount
from boond_partner_central.mappings import (
    BY_PARTNER_CENTRAL_INDEX,
    PARTITION_KEY,
    SORT_KEY,
    Action,
    MappingStore,
    Proposal,
    Ref,
    State,
    boond,
)
from boond_partner_central.matching import CompanyFacts, normalize_name, registrable_domain
from boond_partner_central.partner_central_reader import PartnerCentralReader
from boond_partner_central.review_queue import ToolCaller
from boond_partner_central.settings import Settings

SYNCED: Final = "account_sync"
"""Sort key of the Boond values last seen for a customer account."""
PAGE_SIZE: Final = 200
"""Companies per page: under the Boond server's 50,000-character limit with three fields."""

_ROW: Final = re.compile(
    r"^\[#(\d+)\] \| name: (.*?)(?: \| website: (.*?))?(?: \| country: (.*))?$", re.MULTILINE
)


FIELD_LABELS: Final = {"name": "nom", "website": "site web", "country": "pays"}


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


def full_accounts(reader: PartnerCentralReader) -> list[dict[str, Any]]:
    """Every customer account, with its website and its address.

    ``SearchCustomerAccounts`` gives the name only. Each account is read in turn: Partner
    Central refuses four reads at a time (about 7 accounts per second, one by one).
    """
    return [
        {**summary, "CustomerAccount": reader.get_customer_account(str(summary["Id"]))["Account"]}
        for summary in reader.list_customer_accounts()
    ]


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


def fingerprints(payload: AccountPayload) -> dict[str, str]:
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


# ---- Plan ----


def _same(name: str, payload: AccountPayload, account: CustomerAccount) -> bool:
    """Boond and Partner Central agree on ``name``, whatever the spelling."""
    if name == "name":
        return normalize_name(payload.name) == normalize_name(account.company)
    if name == "website":
        ours, theirs = payload.website, account.website or account.domain
        return registrable_domain(ours) == registrable_domain(theirs)
    return payload.country == account.country


def _compare(
    plan: AccountPlan,
    payload: AccountPayload,
    account: CustomerAccount,
    record: Mapping[str, Any] | None,
) -> None:
    """What to do about an account whose company is in scope."""
    now = fingerprints(payload)
    before = (record or {}).get("seen") or {}
    apart = [n for n in FIELD_LABELS if getattr(payload, n) and not _same(n, payload, account)]
    send = [n for n in apart if (before[n] != now[n] if n in before else not held(n, account))]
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
    summaries = await asyncio.to_thread(full_accounts, reader)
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
        issue = aws_issue(account, company)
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
    plan.create, twins = split_duplicates(candidates, accounts)
    plan.issues += twins
    return plan
