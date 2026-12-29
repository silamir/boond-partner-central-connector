"""Boond account map.

Each Boond company in scope gets a co-sell status and a next action, from
fixed rules (not from Claude). The first status that applies wins:

1. ``active_co_sell``: an open ACE opportunity is linked (table) to one of
    its Boond opportunities, or its customer is most likely this company (then
    only if AWS did not reject it);
2. ``to_register``: an open Boond opportunity carries the AWS tool
    (``Settings.aws_tool``, "aws" by default) without being declared in ACE
    (same rule as ``ace_candidates``, plus the declarations validated and not
    written yet);
3. ``lead_to_work``: an AWS opportunity is still a lead in Boond
    (``Settings.prospect_states``), or a Partner Central lead is linked to the
    company, or is most likely this company, and has not been rejected;
4. ``account_to_activate``: a cross prospect. AWS knows the company as a
    Partner Central customer account and finds it promising (account planning,
    an eligible program or a high solution score), with no co-sell under way;
5. ``no_signal``: an open Boond opportunity, with no AWS component.

"Most likely": a match score of at least ``matching.THRESHOLD``. A customer
account is the company that its partner identifier names
(``Settings.account_prefix``), otherwise the company it is linked or matched to.

Scope: the companies that have an AWS signal (a customer account only if it is
promising) or an open Boond opportunity (Boond states of the open ACE stages,
per ``Settings.boond_states``). With a scope flag (``Settings.accounts_flag``),
only the companies that carry it, for example the demo set of a test Boond
that holds real customers. Without a flag, an ACE customer, a lead or a
customer account outside the scope is searched for in all of Boond.

Read: the ACE opportunities and the customer accounts in the catalog, the
``MAX_LEADS`` most recent leads, and the enrichment notes of the last
``CHANGES_DAYS`` days (``boond_partner_central.enrichment_tracking``).
"""

import asyncio
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from enum import StrEnum
from functools import partial
from typing import Any, Final

from boond_partner_central.account_issues import AccountIssue
from boond_partner_central.account_plan import plan_accounts
from boond_partner_central.account_sources import (
    AccountSignal,
    AceSignal,
    BoondOpportunity,
    Companies,
    LeadSignal,
    Sources,
    account_signals,
    ace_signals,
    flagged_companies,
    lead_signals,
    open_opportunities,
)
from boond_partner_central.ace_candidates import Candidate as AceCandidate
from boond_partner_central.ace_candidates import undeclared
from boond_partner_central.boond_records import flag_id
from boond_partner_central.enrichment_tracking import Cosell, recent_changes
from boond_partner_central.mappings import Ref, State
from boond_partner_central.prospect_leads import AwsOpportunity, aws_leads
from boond_partner_central.settings import Settings

CHANGES_DAYS: Final = 7
"""Enrichment notes of the last days shown with the map (the digest is weekly)."""


class Status(StrEnum):
    ACTIVE_CO_SELL = "active_co_sell"
    TO_REGISTER = "to_register"
    LEAD_TO_WORK = "lead_to_work"
    ACCOUNT_TO_ACTIVATE = "account_to_activate"
    NO_SIGNAL = "no_signal"


STATUS_LABELS: Final[Mapping[Status, str]] = {
    Status.ACTIVE_CO_SELL: "Co-sell actif",
    Status.TO_REGISTER: "Opportunité à déclarer",
    Status.LEAD_TO_WORK: "Lead AWS à traiter",
    Status.ACCOUNT_TO_ACTIVATE: "Compte AWS à activer",
    Status.NO_SIGNAL: "Pas de signal",
}


@dataclass
class Signals:
    """What is known about a company."""

    ace: list[AceSignal] = field(default_factory=list)
    to_register: list[AceCandidate] = field(default_factory=list)
    leads: list[LeadSignal] = field(default_factory=list)
    opportunities: list[BoondOpportunity] = field(default_factory=list)
    prospects: list[AwsOpportunity] = field(default_factory=list)
    """AWS opportunities still leads in Boond, with their Partner Central prospect if any."""
    accounts: list[AccountSignal] = field(default_factory=list)
    """Customer accounts: they bring the company into scope only if promising."""

    @property
    def promising(self) -> list[AccountSignal]:
        return [account for account in self.accounts if account.promising]

    @property
    def accounts_only(self) -> bool:
        """Only customer accounts: the company comes into scope through AWS alone."""
        return not (
            self.ace or self.to_register or self.prospects or self.leads or self.opportunities
        )

    def __bool__(self) -> bool:
        return not self.accounts_only or bool(self.promising)


@dataclass(frozen=True)
class Account:
    company: Ref
    name: str
    status: Status
    next_action: str
    ace: tuple[str, ...] = ()
    boond: tuple[str, ...] = ()
    leads: tuple[str, ...] = ()
    customer_accounts: tuple[str, ...] = ()
    aws_reasons: tuple[str, ...] = ()
    """Why AWS finds a customer account of the company promising."""
    managers: tuple[str, ...] = ()
    """Boond resources in charge of the company or of one of its open opportunities."""
    owner: str | None = None
    """Boond resource in charge of the company itself."""
    ace_stages: tuple[str, ...] = ()
    """Each ACE opportunity with its stage, for the summary of the customer in Boond."""
    since: str | None = None
    """Date of the last status change (``boond_partner_central.account_history``)."""

    def as_dict(self) -> dict[str, Any]:
        return {
            "company": self.company.key,
            "name": self.name,
            "status": self.status.value,
            "status_label": STATUS_LABELS[self.status],
            "next_action": self.next_action,
            "ace_opportunities": list(self.ace),
            "boond_opportunities": list(self.boond),
            "leads": list(self.leads),
            "customer_accounts": list(self.customer_accounts),
            "aws_reasons": list(self.aws_reasons),
            "managers": list(self.managers),
            "owner": self.owner,
            "since": self.since,
        }


@dataclass(frozen=True)
class EnrichmentUpdate:
    """Enrichment note posted in Boond recently: first enrichment or change."""

    company: Ref
    name: str
    subject: str
    """``compte client <id>`` or ``lead <id>``."""
    on: date
    changes: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "company": self.company.key,
            "name": self.name,
            "subject": self.subject,
            "on": self.on.isoformat(),
            "changes": list(self.changes),
        }


@dataclass(frozen=True)
class StatusChange:
    """Recent change of status (``boond_partner_central.account_history``)."""

    company: Ref
    name: str
    before: str
    after: str
    """Labels of both statuses; a company may also enter or leave the map."""
    on: date

    def as_dict(self) -> dict[str, Any]:
        return {
            "company": self.company.key,
            "name": self.name,
            "before": self.before,
            "after": self.after,
            "on": self.on.isoformat(),
        }


@dataclass(frozen=True)
class AccountMap:
    accounts: tuple[Account, ...]
    scope_flag: str | None
    """Boond flag that bounds the scope; none: every company with a signal."""
    catalog: str
    generated_on: date
    unmapped: Mapping[str, int] = field(default_factory=dict)
    """Signals without a Boond company in scope, by kind (counts only)."""
    enrichment_updates: tuple[EnrichmentUpdate, ...] = ()
    """Enrichment notes of the last ``CHANGES_DAYS`` days, most recent first."""
    status_changes: tuple[StatusChange, ...] = ()
    """Status changes of the last ``CHANGES_DAYS`` days, most recent first."""
    issues: tuple[AccountIssue, ...] = ()
    """Customer accounts to check (``boond_partner_central.account_issues``), listed in the
    report. ``as_dict`` only counts them."""
    to_declare: tuple[BoondOpportunity, ...] = ()
    """Open AWS opportunities with no ACE link and no proposal in progress. Not in
    ``as_dict``: for whoever sorts them by manager."""

    def of(self, status: Status) -> list[Account]:
        return [account for account in self.accounts if account.status is status]

    def as_dict(self) -> dict[str, Any]:
        return {
            "generated_on": self.generated_on.isoformat(),
            "scope": f"flag {self.scope_flag}" if self.scope_flag else "all",
            "catalog": self.catalog,
            "counts": {status.value: len(self.of(status)) for status in Status},
            "unmapped": dict(self.unmapped),
            "account_issues": dict(Counter(issue.kind.value for issue in self.issues)),
            "accounts": [account.as_dict() for account in self.accounts],
            "enrichment_updates": [update.as_dict() for update in self.enrichment_updates],
            "status_changes": [change.as_dict() for change in self.status_changes],
        }


# ---- Classification ----


def _date(value: date) -> str:
    return f"{value:%d/%m/%Y}"


def _active_action(signals: Signals, today: date) -> str:
    unlinked = [signal for signal in signals.ace if not signal.linked]
    if unlinked:
        return f"Rapprocher l'opportunité ACE {unlinked[0].opportunity.id} de son opportunité Boond"
    late = [s for s in signals.ace if s.target_close is not None and s.target_close < today]
    if late and late[0].target_close is not None:
        return (
            f"Mettre à jour la date de clôture de l'opportunité ACE {late[0].opportunity.id}, "
            f"dépassée depuis le {_date(late[0].target_close)}"
        )
    first = signals.ace[0]
    return f"Suivre l'opportunité ACE {first.opportunity.id} (étape {first.stage})"


def _register_action(signals: Signals, today: date) -> str:
    first = signals.to_register[0]
    if first.pending_version is not None:
        return f"Valider dans Boond la déclaration ACE proposée pour « {first.title} »"
    if first.in_progress is State.CONFIRMING:
        return f"Confirmer dans Boond l'écriture dans ACE de « {first.title} »"
    if first.in_progress is State.VALIDATED:
        return (
            f"Déclaration de « {first.title} » validée : "
            "l'agent l'écrit dans ACE à son prochain passage"
        )
    return f"Déclarer « {first.title} » (Boond {first.opportunity.id}) dans ACE"


def _prospect_action(prospect: AwsOpportunity) -> str:
    title, ident = prospect.boond.title, prospect.ref.id
    if prospect.lead is None:
        return f"Compléter et qualifier la piste « {title} » (Boond {ident}), sans prospect AWS"
    return f"Qualifier la piste « {title} » (Boond {ident}, prospect AWS {prospect.lead.id})"


def _lead_action(signals: Signals, today: date) -> str:
    if signals.prospects:
        return _prospect_action(signals.prospects[0])
    first = signals.leads[0]
    if first.linked:
        return f"Qualifier le lead {first.lead.id} et ouvrir l'opportunité dans Boond"
    if first.pending:
        return f"Valider dans Boond la reprise du lead {first.lead.id}"
    return f"Reprendre le lead {first.lead.id} dans Boond"


def _account_action(signals: Signals, today: date) -> str:
    first = signals.promising[0]
    why = ", ".join(first.reasons)
    if signals.opportunities:
        opportunity = signals.opportunities[0]
        return (
            f"Proposer une composante AWS dans « {opportunity.title} » "
            f"(Boond {opportunity.ref.id}) : AWS juge le compte prometteur ({why})"
        )
    return (
        f"Ouvrir une piste de co-sell : AWS juge le compte client {first.account.id} "
        f"prometteur ({why})"
    )


def _no_signal_action(signals: Signals, today: date) -> str:
    first = signals.opportunities[0]
    return f"Chercher une composante AWS dans « {first.title} » (Boond {first.ref.id})"


NEXT_ACTION: Final[Mapping[Status, Callable[[Signals, date], str]]] = {
    Status.ACTIVE_CO_SELL: _active_action,
    Status.TO_REGISTER: _register_action,
    Status.LEAD_TO_WORK: _lead_action,
    Status.ACCOUNT_TO_ACTIVATE: _account_action,
    Status.NO_SIGNAL: _no_signal_action,
}


def status_of(signals: Signals) -> Status:
    if signals.ace:
        return Status.ACTIVE_CO_SELL
    if signals.to_register:
        return Status.TO_REGISTER
    if signals.prospects or signals.leads:
        return Status.LEAD_TO_WORK
    if signals.promising:
        return Status.ACCOUNT_TO_ACTIVATE
    return Status.NO_SIGNAL


def classify(company: Ref, name: str, signals: Signals, today: date) -> Account:
    """Status and next action of ``company``; ``signals`` is never empty."""
    status = status_of(signals)
    boond_ids = dict.fromkeys(
        [c.opportunity.id for c in signals.to_register]
        + [p.ref.id for p in signals.prospects]
        + [o.ref.id for o in signals.opportunities]
    )
    leads = [p.lead.id for p in signals.prospects if p.lead] + [s.lead.id for s in signals.leads]
    return Account(
        company=company,
        name=name,
        status=status,
        next_action=NEXT_ACTION[status](signals, today),
        ace=tuple(dict.fromkeys(s.opportunity.id for s in signals.ace)),
        boond=tuple(boond_ids),
        ace_stages=tuple(dict.fromkeys(f"{s.opportunity.id} ({s.stage})" for s in signals.ace)),
        leads=tuple(dict.fromkeys(leads)),
        customer_accounts=tuple(dict.fromkeys(s.account.id for s in signals.accounts)),
        aws_reasons=tuple(dict.fromkeys(r for s in signals.promising for r in s.reasons)),
    )


# ---- Map ----


def group(
    opportunities: Iterable[BoondOpportunity],
    to_register: Iterable[AceCandidate],
    ace: Iterable[AceSignal],
    leads: Iterable[LeadSignal],
    accounts: Iterable[AccountSignal] = (),
) -> dict[Ref, Signals]:
    """Signals of each company, built from the Boond opportunities in scope."""
    by_company: dict[Ref, Signals] = defaultdict(Signals)
    companies = {o.ref: o.company for o in opportunities if o.company is not None}
    for opportunity in opportunities:
        if opportunity.company is not None and not opportunity.aws:
            by_company[opportunity.company].opportunities.append(opportunity)
    for candidate in to_register:
        by_company[companies[candidate.opportunity]].to_register.append(candidate)
    for signal in ace:
        by_company[signal.company].ace.append(signal)
    for lead in leads:
        by_company[lead.company].leads.append(lead)
    for account in accounts:
        by_company[account.company].accounts.append(account)
    return {company: signals for company, signals in by_company.items() if signals}


def managers_of(
    companies: Companies, opportunities: Iterable[BoondOpportunity]
) -> dict[Ref, tuple[str, ...]]:
    """Resources in charge of each company: its own, then those of its open opportunities."""
    found: dict[Ref, dict[str, None]] = defaultdict(dict)
    for company, manager in companies.managers.items():
        found[company][manager.id] = None
    for opportunity in opportunities:
        if opportunity.company is not None and opportunity.manager is not None:
            found[opportunity.company][opportunity.manager.id] = None
    return {company: tuple(managers) for company, managers in found.items()}


STATUS_ORDER: Final = {status: rank for rank, status in enumerate(Status)}


async def _open_in_scope(
    sources: Sources, companies: Companies, settings: Settings
) -> tuple[list[BoondOpportunity], list[BoondOpportunity]]:
    """Open Boond opportunities read, and those of a company in scope."""
    name = settings.accounts_flag
    flag = await flag_id(sources.boond, name) if name else None
    if flag is not None:
        await companies.add(await flagged_companies(sources.boond, flag))
    found = await open_opportunities(sources.boond, settings, flag)
    scoped = [o for o in found if companies.known(o.company) is not None]
    await companies.add(o.company for o in scoped if o.company is not None)
    return found, scoped


async def build_account_map(sources: Sources, *, settings: Settings, today: date) -> AccountMap:
    """Account map of the scope: with a scope flag, only the companies that carry it."""
    companies = Companies(sources.boond, search_everywhere=settings.accounts_flag is None)
    found, scoped = await _open_in_scope(sources, companies, settings)
    reader, store = sources.partner_central, sources.store
    summaries = await asyncio.to_thread(reader.list_opportunities)
    ace, ace_unmapped = await ace_signals(summaries, store, companies, {o.ref: o for o in scoped})
    leads, lead_unmapped = await lead_signals(reader, store, companies)
    customer, account_unmapped = await account_signals(
        reader, store, companies, settings.account_prefix
    )
    known = await aws_leads(store, scoped, settings)
    prospects = [found for found in known if found.is_prospect]
    aws = [AceCandidate(o.ref, o.boond.title) for o in known if not o.is_prospect]
    to_register = await asyncio.to_thread(partial(undeclared, in_progress=True), store, aws)
    signals = group(scoped, to_register, ace, leads, customer)
    for prospect in prospects:
        if prospect.boond.company is not None:
            signals.setdefault(prospect.boond.company, Signals()).prospects.append(prospect)
    await companies.add(c for c, s in signals.items() if not s.accounts_only)
    lost = await companies.add_readable(c for c, s in signals.items() if s.accounts_only)
    account_unmapped += sum(len(signals.pop(company).accounts) for company in lost)
    managers = managers_of(companies, scoped)
    owners = {company: manager.id for company, manager in companies.managers.items()}
    free = {c.opportunity for c in to_register if not (c.pending_version or c.in_progress)}
    accounts = sorted(
        (
            replace(
                classify(c, companies.facts[c].name, s, today),
                managers=managers.get(c, ()),
                owner=owners.get(c),
            )
            for c, s in signals.items()
        ),
        key=lambda account: (STATUS_ORDER[account.status], account.name.lower()),
    )
    return AccountMap(
        accounts=tuple(accounts),
        scope_flag=settings.accounts_flag,
        catalog=reader.catalog,
        generated_on=today,
        unmapped={
            "ace_opportunities": ace_unmapped,
            "leads": lead_unmapped,
            "customer_accounts": account_unmapped,
            "boond_opportunities_without_company": sum(1 for o in found if o.company is None),
        },
        enrichment_updates=tuple(await _updates(sources, companies, today)),
        issues=await _issues(sources, settings),
        to_declare=tuple(o for o in scoped if o.ref in free),
    )


async def _issues(sources: Sources, settings: Settings) -> tuple[AccountIssue, ...]:
    """Customer accounts to check, when the connector keeps them aligned with Boond."""
    if not settings.push_automatic:
        return ()
    plan = await plan_accounts(sources.store, sources.boond, sources.partner_central, settings)
    return tuple(plan.issues)


def cosell_by_company(account_map: AccountMap) -> dict[Ref, Cosell]:
    """What the summary of each customer in Boond takes from the map."""
    return {
        account.company: Cosell(account.ace_stages, account.leads, account.next_action)
        for account in account_map.accounts
    }


async def _updates(sources: Sources, companies: Companies, today: date) -> list[EnrichmentUpdate]:
    """Enrichment notes of the last days about a company in scope."""
    since = today - timedelta(days=CHANGES_DAYS)
    found = await asyncio.to_thread(recent_changes, sources.store, since)
    kept = [change for change in found if companies.known(change.company) is not None]
    lost = await companies.add_readable(change.company for change in kept)
    return [
        EnrichmentUpdate(
            company=change.company,
            name=companies.facts[change.company].name,
            subject=change.what,
            on=datetime.fromisoformat(change.on).date(),
            changes=change.lines,
        )
        for change in kept
        if change.company not in lost
    ]
