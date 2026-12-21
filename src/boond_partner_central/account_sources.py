"""Sources de la carte des comptes (MAP-01) : Boond, Partner Central et la table.

Lit les opportunités Boond ouvertes (recherche projetée, toutes pages), les
sociétés du flag de périmètre s'il y en a un (``Settings.accounts_flag``), les
opportunités ACE ouvertes et les leads récents, et rattache chacun à une
société Boond : par la table quand un lien existe, sinon par rapprochement
(score d'au moins ``matching.THRESHOLD``). Avec un flag de périmètre, seules
ses sociétés comptent ; sans flag, un client ACE ou un lead est cherché dans
tout Boond.
"""

import asyncio
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Final

from boond_partner_central.ace_candidates import aws_tool_ids
from boond_partner_central.boond_companies import company_facts, find_companies
from boond_partner_central.boond_records import BoondReadError, call, read_record, related
from boond_partner_central.hygiene import OPEN_ACE_STAGES, AceSide
from boond_partner_central.leads import Lead, version_of
from boond_partner_central.mappings import (
    Action,
    MappingStore,
    Ref,
    State,
    Subject,
    boond,
    partner_central,
)
from boond_partner_central.matching import THRESHOLD, CompanyFacts, ranked
from boond_partner_central.partner_central_reader import PartnerCentralReader
from boond_partner_central.review_queue import ToolCaller
from boond_partner_central.settings import Settings

PAGE_SIZE: Final = 200
"""Lignes par page : 200 opportunités restent sous la limite de 50 000 caractères du serveur."""
MAX_PAGES: Final = 100
MAX_LEADS: Final = 50
MAX_TITLE: Final = 80
CONCURRENCY: Final = 4
"""Lectures Boond menées en parallèle."""

_ROW: Final = re.compile(r"^\[#(\d+)\](.*)$", re.MULTILINE)
_COMPANY: Final = re.compile(r"\| company: company#(\d+)")
_STATE: Final = re.compile(r"\| state: (\d+)")
_TOOLS: Final = re.compile(r"\| tools: (\[.*?\])")
_TITLE: Final = re.compile(r"\| title: (.*)$")
_TOTAL: Final = re.compile(r"Total: (\d+)")
_TRUNCATED: Final = "Résultats tronqués"


@dataclass(frozen=True)
class BoondOpportunity:
    """Opportunité Boond ouverte, d'après une ligne de recherche projetée."""

    ref: Ref
    company: Ref | None
    state: int | None
    title: str
    aws: bool


@dataclass(frozen=True)
class AceSignal:
    company: Ref
    opportunity: Ref
    stage: str | None
    target_close: date | None
    linked: bool


@dataclass(frozen=True)
class LeadSignal:
    company: Ref
    lead: Ref
    linked: bool
    pending: bool = False
    """Reprise dans Boond déjà proposée, en attente du commercial."""


@dataclass(frozen=True)
class Sources:
    """Où lire : Gateway Boond, Partner Central et table des correspondances."""

    boond: ToolCaller
    partner_central: PartnerCentralReader
    store: MappingStore


# ---- Boond ----


def _short(title: str) -> str:
    title = " ".join(title.split())
    return title if len(title) <= MAX_TITLE else title[: MAX_TITLE - 1] + "…"


def parse_row(ident: str, rest: str, aws_tools: frozenset[str]) -> BoondOpportunity:
    """Opportunité d'une ligne projetée ``[#id] | company: … | state: … | tools: … | title: …``."""
    company, state = _COMPANY.search(rest), _STATE.search(rest)
    tools, title = _TOOLS.search(rest), _TITLE.search(rest)
    names = json.loads(tools.group(1)) if tools else []
    return BoondOpportunity(
        ref=boond("opportunity", ident),
        company=boond("company", company.group(1)) if company else None,
        state=int(state.group(1)) if state else None,
        title=_short(title.group(1)) if title else "",
        aws=any(str(name).strip().lower() in aws_tools for name in names),
    )


def open_boond_states(states: Mapping[int, str]) -> list[int]:
    """États Boond dont l'étape ACE est ouverte (``Settings.boond_states``)."""
    return sorted(state for state, stage in states.items() if stage in OPEN_ACE_STAGES)


async def open_opportunities(
    client: ToolCaller, settings: Settings, flag: int | None
) -> list[BoondOpportunity]:
    """Opportunités Boond ouvertes, avec leur société et leurs outils, toutes pages."""
    aws_tools = frozenset(ident.lower() for ident in await aws_tool_ids(client, settings.aws_tool))
    query: dict[str, Any] = {
        "opportunityStates": open_boond_states(settings.boond_states),
        "fields": ["company", "state", "tools", "title"],
        "pageSize": PAGE_SIZE,
    }
    if flag is not None:
        query["flags"] = [flag]
    found: dict[str, BoondOpportunity] = {}
    for page in range(1, MAX_PAGES + 1):
        text = await call(client, "boond_opportunities_search", {**query, "page": page})
        if _TRUNCATED in text:
            raise BoondReadError("boond_opportunities_search : page tronquée")
        rows = _ROW.findall(text)
        found.update((ident, parse_row(ident, rest, aws_tools)) for ident, rest in rows)
        total = _TOTAL.search(text)
        if len(rows) < PAGE_SIZE or total is None or len(found) >= int(total.group(1)):
            break
    return list(found.values())


async def flag_id(client: ToolCaller, name: str) -> int:
    """Identifiant Boond du flag ``name`` (``Settings.accounts_flag``)."""
    text = await call(client, "boond_flags_search", {"keywords": name})
    found = re.search(rf"^\[flag #(\d+)\] \| {re.escape(name)}$", text, re.MULTILINE)
    if found is None:
        raise BoondReadError(f"flag « {name} » absent de Boond")
    return int(found.group(1))


async def flagged_companies(client: ToolCaller, flag: int) -> list[Ref]:
    text = await call(
        client, "boond_companies_search", {"flags": [flag], "fields": ["name"], "pageSize": 500}
    )
    return [boond("company", ident) for ident, _ in _ROW.findall(text)]


class Companies:
    """Sociétés du périmètre, ce qui les identifie, et leur rapprochement."""

    def __init__(self, client: ToolCaller, *, search_everywhere: bool) -> None:
        self.client = client
        self.search_everywhere = search_everywhere
        self._limit = asyncio.Semaphore(CONCURRENCY)
        self.facts: dict[Ref, CompanyFacts] = {}

    async def add(self, refs: Iterable[Ref]) -> None:
        missing = [ref for ref in dict.fromkeys(refs) if ref not in self.facts]
        found = await asyncio.gather(*(self._read(ref) for ref in missing))
        self.facts.update(zip(missing, found, strict=True))

    async def _read(self, ref: Ref) -> CompanyFacts:
        async with self._limit:
            return await company_facts(self.client, ref)

    def known(self, ref: Ref | None) -> Ref | None:
        """``ref`` s'il est dans le périmètre ; sans flag de périmètre, toute société y entre."""
        if ref is None or (ref not in self.facts and not self.search_everywhere):
            return None
        return ref

    async def match(self, facts: CompanyFacts) -> Ref | None:
        """Société qui est sûrement ``facts`` : du périmètre, ou sans flag de tout Boond."""
        best = ranked(facts, self.facts.items())
        if best and best[0].score.value >= THRESHOLD:
            return best[0].key
        if not self.search_everywhere:
            return None
        async with self._limit:
            found = await find_companies(self.client, facts)
        if found and found[0].score.value >= THRESHOLD:
            return found[0].key
        return None

    async def of_opportunity(
        self, opportunity: Ref, known: Mapping[Ref, BoondOpportunity]
    ) -> Ref | None:
        """Société d'une opportunité Boond, lue si elle n'est pas parmi les ouvertes."""
        if opportunity.kind == "company":
            return self.known(opportunity)
        if opportunity in known:
            return self.known(known[opportunity].company)
        async with self._limit:
            data = await read_record(self.client, "boond_opportunities_information", opportunity.id)
        company = related(data, "company")
        return self.known(boond("company", company) if company else None)


# ---- Partner Central ----


def customer_facts(summary: Mapping[str, Any]) -> CompanyFacts:
    """Client d'un résumé ``ListOpportunities``."""
    account = (summary.get("Customer") or {}).get("Account") or {}
    country = (account.get("Address") or {}).get("CountryCode") or ""
    return CompanyFacts(
        name=str(account.get("CompanyName") or ""),
        website=str(account.get("WebsiteUrl") or ""),
        country=str(country),
    )


async def _ace_signal(
    summary: Mapping[str, Any],
    store: MappingStore,
    companies: Companies,
    opportunities: Mapping[Ref, BoondOpportunity],
) -> AceSignal | None:
    side = AceSide.from_summary(summary)
    links = await asyncio.to_thread(store.links_of, side.ref)
    for link in links:
        company = await companies.of_opportunity(link.boond, opportunities)
        if company is not None:
            return AceSignal(company, side.ref, side.stage, side.target_close, linked=True)
    company = None if links else await companies.match(customer_facts(summary))
    if company is None:
        return None
    return AceSignal(company, side.ref, side.stage, side.target_close, linked=False)


async def ace_signals(
    summaries: Sequence[Mapping[str, Any]],
    store: MappingStore,
    companies: Companies,
    opportunities: Mapping[Ref, BoondOpportunity],
) -> tuple[list[AceSignal], int]:
    """Opportunités ACE ouvertes et leur société ; nombre de celles sans société."""
    opened = [summary for summary in summaries if AceSide.from_summary(summary).is_open]
    found = await asyncio.gather(
        *(_ace_signal(summary, store, companies, opportunities) for summary in opened)
    )
    signals = [signal for signal in found if signal is not None]
    return signals, len(found) - len(signals)


async def _lead_signal(
    reader: PartnerCentralReader, store: MappingStore, companies: Companies, lead: Ref
) -> LeadSignal | None:
    links = await asyncio.to_thread(store.links_of, lead)
    if links:
        known = (companies.known(link.boond) for link in links)
        company = next((ref for ref in known if ref is not None), None)
        return LeadSignal(company, lead, linked=True) if company else None
    details = Lead.from_engagement(await asyncio.to_thread(reader.get_lead, lead.id))
    company = await companies.match(details.facts)
    if company is None:
        return None
    proposal = await asyncio.to_thread(store.get, Subject(lead, Action.LEAD_TO_BOOND))
    pending = proposal is not None and proposal.state is State.PROPOSED
    return LeadSignal(company, lead, linked=False, pending=pending)


async def lead_signals(
    reader: PartnerCentralReader, store: MappingStore, companies: Companies
) -> tuple[list[LeadSignal], int]:
    """Leads récents, non refusés, et leur société ; nombre de ceux sans société."""
    summaries = await asyncio.to_thread(reader.list_leads)
    recent = sorted(summaries, key=version_of, reverse=True)[:MAX_LEADS]
    leads = [partner_central("lead", str(summary["Id"])) for summary in recent]
    refused = await asyncio.gather(*(asyncio.to_thread(_refused, store, lead) for lead in leads))
    kept = [lead for lead, out in zip(leads, refused, strict=True) if not out]
    found = await asyncio.gather(*(_lead_signal(reader, store, companies, lead) for lead in kept))
    signals = [signal for signal in found if signal is not None]
    return signals, len(found) - len(signals)


def _refused(store: MappingStore, lead: Ref) -> bool:
    proposal = store.get(Subject(lead, Action.LEAD_TO_BOOND))
    return proposal is not None and proposal.state is State.REFUSED
