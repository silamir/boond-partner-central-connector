"""Account map sources: Boond, Partner Central and the table.

Reads the open Boond opportunities (projected search, all pages), the
companies of the scope flag if there is one (``Settings.accounts_flag``), the
open ACE opportunities, the recent leads and the customer accounts, and
attaches each one to a Boond company: through the table when a link exists,
otherwise by matching (score of at least ``matching.THRESHOLD``). A customer
account whose partner identifier names a Boond company
(``Settings.account_prefix``) is attached to it with no matching. With a scope
flag, only its companies count; without a flag, an ACE customer, a lead or a
customer account is searched for in all of Boond.
"""

import asyncio
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Final

from boond_partner_central.ace_candidates import aws_tool_ids
from boond_partner_central.boond_companies import facts_of, find_companies
from boond_partner_central.boond_records import BoondReadError, call, read_record, related
from boond_partner_central.customer_accounts import CustomerAccount
from boond_partner_central.hygiene import OPEN_ACE_STAGES, AceSide
from boond_partner_central.leads import Lead, version_of
from boond_partner_central.mappings import (
    Action,
    Link,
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
"""Rows per page: 200 opportunities stay under the server's 50,000-character limit."""
MAX_PAGES: Final = 100
MAX_LEADS: Final = 50
MAX_TITLE: Final = 80
CONCURRENCY: Final = 4
"""Number of Boond reads run concurrently."""

_ROW: Final = re.compile(r"^\[#(\d+)\](.*)$", re.MULTILINE)
_COMPANY: Final = re.compile(r"\| company: company#(\d+)")
_MANAGER: Final = re.compile(r"\| mainManager: resource#(\d+)")
_STATE: Final = re.compile(r"\| state: (\d+)")
_TOOLS: Final = re.compile(r"\| tools: (\[.*?\])")
_TITLE: Final = re.compile(r"\| title: (.*)$")
_TOTAL: Final = re.compile(r"Total: (\d+)")
_TRUNCATED: Final = "Résultats tronqués"


@dataclass(frozen=True)
class BoondOpportunity:
    """Open Boond opportunity, from a projected search row."""

    ref: Ref
    company: Ref | None
    state: int | None
    title: str
    aws: bool
    manager: Ref | None = None
    """Resource in charge of the opportunity."""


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
    """Import of the lead into Boond already proposed, awaiting the salesperson."""


@dataclass(frozen=True)
class AccountSignal:
    """Partner Central customer account of the company, and what AWS thinks of it."""

    company: Ref
    account: Ref
    status: str
    promising: bool
    reasons: tuple[str, ...] = ()
    """Why AWS finds it promising (``AccountEnrichment.reasons``)."""


@dataclass(frozen=True)
class Sources:
    """Where to read: Boond Gateway, Partner Central and the links and proposals table."""

    boond: ToolCaller
    partner_central: PartnerCentralReader
    store: MappingStore


# ---- Boond ----


def _short(title: str) -> str:
    title = " ".join(title.split())
    return title if len(title) <= MAX_TITLE else title[: MAX_TITLE - 1] + "…"


def parse_row(ident: str, rest: str, aws_tools: frozenset[str]) -> BoondOpportunity:
    """Opportunity of a projected row ``[#id] | company: … | state: … | … | title: …``."""
    manager = _MANAGER.search(rest)
    company, state = _COMPANY.search(rest), _STATE.search(rest)
    tools, title = _TOOLS.search(rest), _TITLE.search(rest)
    names = json.loads(tools.group(1)) if tools else []
    return BoondOpportunity(
        ref=boond("opportunity", ident),
        company=boond("company", company.group(1)) if company else None,
        state=int(state.group(1)) if state else None,
        title=_short(title.group(1)) if title else "",
        aws=any(str(name).strip().lower() in aws_tools for name in names),
        manager=boond("resource", manager.group(1)) if manager else None,
    )


def open_boond_states(states: Mapping[int, str]) -> list[int]:
    """Boond states whose ACE stage is open (``Settings.boond_states``)."""
    return sorted(state for state, stage in states.items() if stage in OPEN_ACE_STAGES)


async def open_opportunities(
    client: ToolCaller, settings: Settings, flag: int | None
) -> list[BoondOpportunity]:
    """Open Boond opportunities, with their company and their tools, all pages."""
    aws_tools = frozenset(ident.lower() for ident in await aws_tool_ids(client, settings.aws_tool))
    query: dict[str, Any] = {
        "opportunityStates": open_boond_states(settings.boond_states),
        "fields": ["company", "state", "tools", "mainManager", "title"],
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


async def flagged_companies(client: ToolCaller, flag: int) -> list[Ref]:
    text = await call(
        client, "boond_companies_search", {"flags": [flag], "fields": ["name"], "pageSize": 500}
    )
    return [boond("company", ident) for ident, _ in _ROW.findall(text)]


class Companies:
    """Companies in scope, what identifies them, and how to match them."""

    def __init__(self, client: ToolCaller, *, search_everywhere: bool) -> None:
        self.client = client
        self.search_everywhere = search_everywhere
        self._limit = asyncio.Semaphore(CONCURRENCY)
        self.facts: dict[Ref, CompanyFacts] = {}
        self.managers: dict[Ref, Ref] = {}
        """Resource in charge of each company read, when Boond gives one."""

    async def add(self, refs: Iterable[Ref]) -> None:
        missing = [ref for ref in dict.fromkeys(refs) if ref not in self.facts]
        found = await asyncio.gather(*(self._read(ref) for ref in missing))
        self.facts.update(zip(missing, found, strict=True))

    async def add_readable(self, refs: Iterable[Ref]) -> set[Ref]:
        """Like ``add``, but leave out the companies Boond cannot read; return them.

        A customer account may name a company deleted from Boond since.
        """
        missing = [ref for ref in dict.fromkeys(refs) if ref not in self.facts]
        found = await asyncio.gather(*(self._read(ref) for ref in missing), return_exceptions=True)
        lost = set()
        for ref, facts in zip(missing, found, strict=True):
            if isinstance(facts, BoondReadError):
                lost.add(ref)
            elif isinstance(facts, BaseException):
                raise facts
            else:
                self.facts[ref] = facts
        return lost

    async def _read(self, ref: Ref) -> CompanyFacts:
        async with self._limit:
            data = await read_record(self.client, "boond_companies_information", ref.id)
        manager = related(data, "mainManager")
        if manager:
            self.managers[ref] = boond("resource", manager)
        return facts_of(data)

    def known(self, ref: Ref | None) -> Ref | None:
        """``ref`` if it is in scope; without a scope flag, every company is in scope."""
        if ref is None or (ref not in self.facts and not self.search_everywhere):
            return None
        return ref

    async def match(self, facts: CompanyFacts) -> Ref | None:
        """Company that is most likely ``facts``: in scope or, without a flag, anywhere in Boond."""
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
        """Company of a Boond opportunity, read if the opportunity is not among the open ones."""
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
    """Customer of a ``ListOpportunities`` summary."""
    account = (summary.get("Customer") or {}).get("Account") or {}
    country = (account.get("Address") or {}).get("CountryCode") or ""
    return CompanyFacts(
        name=str(account.get("CompanyName") or ""),
        website=str(account.get("WebsiteUrl") or ""),
        country=str(country),
    )


async def _ace_signal(
    summary: Mapping[str, Any],
    side: AceSide,
    links: Sequence[Link],
    companies: Companies,
    opportunities: Mapping[Ref, BoondOpportunity],
) -> AceSignal | None:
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
    """Active ACE opportunities and their company; number of those without a company.

    Left out: the closed ones, and those AWS rejected that no Boond object is linked to.
    """
    sides = [(summary, AceSide.from_summary(summary)) for summary in summaries]
    opened = [(summary, side) for summary, side in sides if side.is_open]
    links = await asyncio.gather(
        *(asyncio.to_thread(store.links_of, side.ref) for _, side in opened)
    )
    found = await asyncio.gather(
        *(
            _ace_signal(summary, side, linked, companies, opportunities)
            for (summary, side), linked in zip(opened, links, strict=True)
            if side.is_active(linked=bool(linked))
        )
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
    """Recent leads to work, and their company; number of those without a company.

    Left out: those rejected, and the prospects of a Boond opportunity.
    """
    summaries = await asyncio.to_thread(reader.list_leads)
    recent = sorted(summaries, key=version_of, reverse=True)[:MAX_LEADS]
    leads = [partner_central("lead", str(summary["Id"])) for summary in recent]
    left_out = await asyncio.gather(*(asyncio.to_thread(_left_out, store, lead) for lead in leads))
    kept = [lead for lead, out in zip(leads, left_out, strict=True) if not out]
    found = await asyncio.gather(*(_lead_signal(reader, store, companies, lead) for lead in kept))
    signals = [signal for signal in found if signal is not None]
    return signals, len(found) - len(signals)


def _left_out(store: MappingStore, lead: Ref) -> bool:
    """Rejected, or the prospect of a Boond opportunity: that one is on the map itself."""
    if any(link.boond.kind == "opportunity" for link in store.links_of(lead)):
        return True
    proposal = store.get(Subject(lead, Action.LEAD_TO_BOOND))
    return proposal is not None and proposal.state is State.REFUSED


async def _account_signal(
    account: CustomerAccount, store: MappingStore, companies: Companies, prefix: str
) -> AccountSignal | None:
    named = account.boond_company(prefix)
    if named is not None:
        company = companies.known(named)
    else:
        links = await asyncio.to_thread(store.links_of, account.ref)
        known = (companies.known(link.boond) for link in links if link.boond.kind == "company")
        company = next((ref for ref in known if ref is not None), None)
        if company is None and not links:
            company = await companies.match(account.facts)
    if company is None:
        return None
    reasons = tuple(account.enrichment.reasons()) if account.promising else ()
    return AccountSignal(company, account.ref, account.status, account.promising, reasons)


async def account_signals(
    reader: PartnerCentralReader, store: MappingStore, companies: Companies, prefix: str
) -> tuple[list[AccountSignal], int]:
    """Customer accounts and their company; number of those without a company in scope."""
    summaries = await asyncio.to_thread(reader.list_customer_accounts)
    accounts = [CustomerAccount.from_payload(summary) for summary in summaries]
    found = await asyncio.gather(
        *(_account_signal(account, store, companies, prefix) for account in accounts)
    )
    signals = [signal for signal in found if signal is not None]
    return signals, len(found) - len(signals)
