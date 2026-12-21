"""Boond account map.

Each Boond company in scope gets a co-sell status and a next action, from
fixed rules (not from Claude). The first status that applies wins:

1. ``active_co_sell``: an open ACE opportunity is linked (table) to one of
    its Boond opportunities, or its customer is most likely this company;
2. ``to_register``: an open Boond opportunity carries the AWS tool
    (``Settings.aws_tool``, "aws" by default) without being declared in ACE
    (same rule as ``ace_candidates``, plus the declarations validated and not
    written yet);
3. ``lead_to_work``: a Partner Central lead is linked to it, or is most
    likely this company, and has not been rejected;
4. ``no_signal``: an open Boond opportunity, with no AWS component.

"Most likely": a match score of at least ``matching.THRESHOLD``.

Scope: the companies that have an AWS signal or an open Boond opportunity
(Boond states of the open ACE stages, per ``Settings.boond_states``). With a
scope flag (``Settings.accounts_flag``), only the companies that carry it, for
example the demo set of a test Boond that holds real customers. Without a
flag, an ACE customer or a lead outside the scope is searched for in all of
Boond.

Read: the ACE opportunities in the catalog, and the ``MAX_LEADS`` most recent
leads.
"""

import asyncio
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum
from functools import partial
from typing import Any, Final

from boond_partner_central.account_sources import (
    AceSignal,
    BoondOpportunity,
    Companies,
    LeadSignal,
    Sources,
    ace_signals,
    flag_id,
    flagged_companies,
    lead_signals,
    open_opportunities,
)
from boond_partner_central.ace_candidates import Candidate as AceCandidate
from boond_partner_central.ace_candidates import undeclared
from boond_partner_central.mappings import Ref, State
from boond_partner_central.settings import Settings


class Status(StrEnum):
    ACTIVE_CO_SELL = "active_co_sell"
    TO_REGISTER = "to_register"
    LEAD_TO_WORK = "lead_to_work"
    NO_SIGNAL = "no_signal"


STATUS_LABELS: Final[Mapping[Status, str]] = {
    Status.ACTIVE_CO_SELL: "Co-sell actif",
    Status.TO_REGISTER: "Opportunité à déclarer",
    Status.LEAD_TO_WORK: "Lead AWS à traiter",
    Status.NO_SIGNAL: "Pas de signal",
}


@dataclass
class Signals:
    """What is known about a company."""

    ace: list[AceSignal] = field(default_factory=list)
    to_register: list[AceCandidate] = field(default_factory=list)
    leads: list[LeadSignal] = field(default_factory=list)
    opportunities: list[BoondOpportunity] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.ace or self.to_register or self.leads or self.opportunities)


@dataclass(frozen=True)
class Account:
    company: Ref
    name: str
    status: Status
    next_action: str
    ace: tuple[str, ...] = ()
    boond: tuple[str, ...] = ()
    leads: tuple[str, ...] = ()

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

    def of(self, status: Status) -> list[Account]:
        return [account for account in self.accounts if account.status is status]

    def as_dict(self) -> dict[str, Any]:
        return {
            "generated_on": self.generated_on.isoformat(),
            "scope": f"flag {self.scope_flag}" if self.scope_flag else "all",
            "catalog": self.catalog,
            "counts": {status.value: len(self.of(status)) for status in Status},
            "unmapped": dict(self.unmapped),
            "accounts": [account.as_dict() for account in self.accounts],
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


def _lead_action(signals: Signals, today: date) -> str:
    first = signals.leads[0]
    if first.linked:
        return f"Qualifier le lead {first.lead.id} et ouvrir l'opportunité dans Boond"
    if first.pending:
        return f"Valider dans Boond la reprise du lead {first.lead.id}"
    return f"Reprendre le lead {first.lead.id} dans Boond"


def _no_signal_action(signals: Signals, today: date) -> str:
    first = signals.opportunities[0]
    return f"Chercher une composante AWS dans « {first.title} » (Boond {first.ref.id})"


NEXT_ACTION: Final[Mapping[Status, Callable[[Signals, date], str]]] = {
    Status.ACTIVE_CO_SELL: _active_action,
    Status.TO_REGISTER: _register_action,
    Status.LEAD_TO_WORK: _lead_action,
    Status.NO_SIGNAL: _no_signal_action,
}


def status_of(signals: Signals) -> Status:
    if signals.ace:
        return Status.ACTIVE_CO_SELL
    if signals.to_register:
        return Status.TO_REGISTER
    if signals.leads:
        return Status.LEAD_TO_WORK
    return Status.NO_SIGNAL


def classify(company: Ref, name: str, signals: Signals, today: date) -> Account:
    """Status and next action of ``company``; ``signals`` is never empty."""
    status = status_of(signals)
    boond_ids = dict.fromkeys(
        [c.opportunity.id for c in signals.to_register] + [o.ref.id for o in signals.opportunities]
    )
    return Account(
        company=company,
        name=name,
        status=status,
        next_action=NEXT_ACTION[status](signals, today),
        ace=tuple(dict.fromkeys(s.opportunity.id for s in signals.ace)),
        boond=tuple(boond_ids),
        leads=tuple(dict.fromkeys(s.lead.id for s in signals.leads)),
    )


# ---- Map ----


def group(
    opportunities: Iterable[BoondOpportunity],
    to_register: Iterable[AceCandidate],
    ace: Iterable[AceSignal],
    leads: Iterable[LeadSignal],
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
    return dict(by_company)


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
    aws = [AceCandidate(o.ref, o.title) for o in scoped if o.aws]
    to_register = await asyncio.to_thread(partial(undeclared, in_progress=True), store, aws)
    signals = group(scoped, to_register, ace, leads)
    await companies.add(signals)
    accounts = sorted(
        (classify(c, companies.facts[c].name, s, today) for c, s in signals.items() if s),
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
            "boond_opportunities_without_company": sum(1 for o in found if o.company is None),
        },
    )
