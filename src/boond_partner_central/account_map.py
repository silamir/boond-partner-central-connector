"""Carte des comptes Boond (MAP-01).

Chaque société Boond du périmètre reçoit un statut co-sell et une prochaine
action, par des règles fixes (pas par Claude). Le premier statut qui
s'applique l'emporte :

1. ``active_co_sell`` : une opportunité ACE ouverte est liée (table) à l'une
    de ses opportunités Boond, ou son client est sûrement cette société ;
2. ``to_register`` : une opportunité Boond ouverte porte l'outil AWS
    (``Settings.aws_tool``, « aws » par défaut) sans être déclarée dans ACE
    (même règle qu'``ace_candidates``) ;
3. ``lead_to_work`` : un lead Partner Central lui est lié, ou est sûrement
    cette société, sans avoir été refusé ;
4. ``no_signal`` : une opportunité Boond ouverte, sans composante AWS.

« Sûrement » : score de rapprochement d'au moins ``matching.THRESHOLD``.

Périmètre : les sociétés qui ont un signal AWS ou une opportunité Boond
ouverte (états Boond des étapes ACE ouvertes, d'après ``Settings.boond_states``).
Avec un flag de périmètre (``Settings.accounts_flag``), seulement les sociétés
qui le portent, par exemple le jeu de démo d'un Boond de test qui contient
de vrais clients. Sans flag, un client ACE ou un lead absent du périmètre est
cherché dans tout Boond.

Sont lus : les opportunités ACE du catalog, et les ``MAX_LEADS`` leads les
plus récents.
"""

import asyncio
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum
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
from boond_partner_central.mappings import Ref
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
    """Ce que l'on sait d'une société."""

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
    """Flag Boond qui délimite le périmètre ; aucun : toutes les sociétés à signal."""
    catalog: str
    generated_on: date
    unmapped: Mapping[str, int] = field(default_factory=dict)
    """Signaux sans société Boond du périmètre, par nature (comptes seulement)."""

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


# ---- Classement ----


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
    """Statut et prochaine action de ``company`` ; ``signals`` n'est jamais vide."""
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


# ---- Carte ----


def group(
    opportunities: Iterable[BoondOpportunity],
    to_register: Iterable[AceCandidate],
    ace: Iterable[AceSignal],
    leads: Iterable[LeadSignal],
) -> dict[Ref, Signals]:
    """Signaux de chaque société, à partir des opportunités Boond de son périmètre."""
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
    """Opportunités Boond ouvertes lues, et celles d'une société du périmètre."""
    name = settings.accounts_flag
    flag = await flag_id(sources.boond, name) if name else None
    if flag is not None:
        await companies.add(await flagged_companies(sources.boond, flag))
    found = await open_opportunities(sources.boond, settings, flag)
    scoped = [o for o in found if companies.known(o.company) is not None]
    await companies.add(o.company for o in scoped if o.company is not None)
    return found, scoped


async def build_account_map(sources: Sources, *, settings: Settings, today: date) -> AccountMap:
    """Carte des comptes du périmètre : avec un flag de périmètre, ses seules sociétés."""
    companies = Companies(sources.boond, search_everywhere=settings.accounts_flag is None)
    found, scoped = await _open_in_scope(sources, companies, settings)
    reader, store = sources.partner_central, sources.store
    summaries = await asyncio.to_thread(reader.list_opportunities)
    ace, ace_unmapped = await ace_signals(summaries, store, companies, {o.ref: o for o in scoped})
    leads, lead_unmapped = await lead_signals(reader, store, companies)
    aws = [AceCandidate(o.ref, o.title) for o in scoped if o.aws]
    signals = group(scoped, await asyncio.to_thread(undeclared, store, aws), ace, leads)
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
