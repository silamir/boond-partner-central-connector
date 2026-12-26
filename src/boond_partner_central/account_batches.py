"""Boond companies to send to Partner Central, and the batches of the first validation.

**What is sent.** The Boond companies in the states of ``Settings.push_company_states``
(Prospect and Client, for example), within the scope flag if there is one
(``Settings.accounts_flag``), that Partner Central does not know yet: no customer account
names them (``Settings.account_prefix``), and no link or proposal is recorded for them. Each
one becomes a customer account with its name, its website, its country, and the partner
identifier ``BOOND-CSOC<id>`` (``AccountPayload``).

**First validation.** ``propose_batches`` groups up to ``Settings.push_batch_size``
companies in one Boond action flagged « ACE à valider ». One decision covers the whole batch;
each company keeps its own proposal in the table (``account_to_pc``), and a refused batch is
not proposed again. The second validation and the write are in
``boond_partner_central.account_push``.

**What is written is what was validated.** The version of a proposal is a fingerprint of the
fields sent (``AccountPayload.version``). The table keeps the identifiers and this
fingerprint only, never the company's name.
"""

import asyncio
import hashlib
import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from boond_partner_central.account_sources import flag_id
from boond_partner_central.ace_draft import website_url
from boond_partner_central.boond_companies import company_facts
from boond_partner_central.boond_records import BoondReadError, call
from boond_partner_central.customer_accounts import company_of, partner_account_id
from boond_partner_central.mappings import (
    Action,
    MappingStore,
    Proposal,
    Ref,
    State,
    Subject,
    TransitionRefused,
    boond,
)
from boond_partner_central.matching import CompanyFacts
from boond_partner_central.partner_central_reader import PartnerCentralReader
from boond_partner_central.review_queue import (
    PENDING_FLAG,
    REFUSED_FLAG,
    TITLES,
    VALIDATED_FLAG,
    Anchor,
    BoondReviewQueue,
    ReviewError,
    ToolCaller,
)
from boond_partner_central.settings import Settings

SOURCE_CHANGED: Final = "source_changed"
"""Error of a company changed in Boond since its validation: proposed again later."""
TITLE: Final = TITLES[Action.ACCOUNT_TO_PC]

PAGE_SIZE: Final = 500
MAX_PAGES: Final = 40
MAX_NAME: Final = 120
CONCURRENCY: Final = 4

_ROW: Final = re.compile(r"^\[#(\d+)\]", re.MULTILINE)
_TOTAL: Final = re.compile(r"Total: (\d+)")
_TRUNCATED: Final = "Résultats tronqués"
_COUNTRY: Final = re.compile(r"[A-Z]{2}")


@dataclass(frozen=True)
class AccountPayload:
    """Customer account to create for a Boond company: exactly what is sent."""

    company: Ref
    partner_id: str
    name: str
    website: str = ""
    country: str = ""
    """Two-letter ISO code."""

    @classmethod
    def of(cls, company: Ref, facts: CompanyFacts, prefix: str) -> "AccountPayload | None":
        """What to send for ``company``; ``None`` if it has no name."""
        name = " ".join(facts.name.split())[:MAX_NAME]
        if not name:
            return None
        website = website_url(facts.website)
        return cls(
            company=company,
            partner_id=partner_account_id(company, prefix),
            name=name,
            website=website if 4 <= len(website) <= 255 else "",
            country=facts.country if _COUNTRY.fullmatch(facts.country) else "",
        )

    @property
    def version(self) -> str:
        """Fingerprint of the fields sent: the version validated in Boond."""
        fields = [self.partner_id, self.name, self.website, self.country]
        text = json.dumps(fields, ensure_ascii=False)
        return hashlib.sha256(text.encode()).hexdigest()[:16]

    def request(self, catalog: str) -> dict[str, Any]:
        """Arguments of ``CreateCustomerAccount``, without the idempotency token."""
        account: dict[str, Any] = {"CompanyName": self.name}
        if self.website:
            account["WebsiteUrl"] = self.website
        if self.country:
            account["Address"] = {"CountryCode": self.country}
        return {"Catalog": catalog, "Account": account, "PartnerAccountIdentifier": self.partner_id}

    @property
    def client_token(self) -> str:
        """Same company, same fields: Partner Central creates the account only once."""
        return f"{self.partner_id}-{self.version}"

    def line(self) -> str:
        return (
            f"- Société Boond {self.company.id} · {self.name} · "
            f"{self.website or 'sans site web'} · {self.country or 'pays inconnu'}"
        )

    def write_line(self, catalog: str) -> str:
        fields = [
            f"CompanyName « {self.name} »",
            *([f"WebsiteUrl {self.website}"] if self.website else []),
            *([f"CountryCode {self.country}"] if self.country else []),
        ]
        return (
            f"- CreateCustomerAccount · catalog {catalog} · PartnerAccountIdentifier "
            f"{self.partner_id} · {' · '.join(fields)}"
        )


def batch_lines(payloads: Sequence[AccountPayload], catalog: str) -> list[str]:
    """Text of the first validation: the batch and what to do."""
    return [
        f"Co-sell AWS · {TITLE} · à valider",
        "Proposition de l'agent Boond Co-sell Copilot : "
        f"{len(payloads)} sociétés Boond à déclarer comme comptes clients Partner Central "
        f"(catalog {catalog}). AWS les rapprochera de ses clients et les enrichira : "
        "programmes, scores, plan de compte.",
        "",
        *(payload.line() for payload in payloads),
        "",
        f"Pour décider, remplacez le flag « {PENDING_FLAG} » de cette action par "
        f"« {VALIDATED_FLAG} » ou « {REFUSED_FLAG} » : la décision vaut pour tout le lot. "
        "Un lot refusé n'est pas reproposé. Rien n'est écrit dans Partner Central sans "
        "votre validation, puis votre confirmation de la liste exacte des comptes.",
    ]


async def companies_in_states(
    client: ToolCaller, states: Iterable[int], flag: int | None
) -> list[Ref]:
    """Boond companies in ``states`` (and carrying ``flag``, if set), all pages."""
    query: dict[str, Any] = {"states": list(states), "fields": ["name"], "pageSize": PAGE_SIZE}
    if flag is not None:
        query["flags"] = [flag]
    found: dict[str, Ref] = {}
    for page in range(1, MAX_PAGES + 1):
        text = await call(client, "boond_companies_search", {**query, "page": page})
        if _TRUNCATED in text:
            raise BoondReadError("boond_companies_search : page tronquée")
        ids = _ROW.findall(text)
        found.update((ident, boond("company", ident)) for ident in ids)
        total = _TOTAL.search(text)
        if len(ids) < PAGE_SIZE or total is None or len(found) >= int(total.group(1)):
            break
    return list(found.values())


@dataclass(frozen=True)
class Known:
    """What the table and Partner Central already know about the companies."""

    excluded: frozenset[Ref]
    """Companies in Partner Central, or whose send is proposed or decided."""
    orphans: tuple[Ref, ...]
    """Companies proposed whose batch never reached Boond: proposed again first."""


def _orphan(proposal: Proposal) -> bool:
    """A company proposed whose batch never reached Boond."""
    return (
        proposal.subject.action is Action.ACCOUNT_TO_PC
        and proposal.state is State.PROPOSED
        and proposal.review is None
    )


def _excludes(proposal: Proposal) -> bool:
    """A proposal that keeps its company out of new batches."""
    action, state = proposal.subject.action, proposal.state
    if action is Action.ACCOUNT_MAPPING:
        return state is State.WRITTEN
    changed = state is State.ERROR and proposal.error_code == SOURCE_CHANGED
    return action is Action.ACCOUNT_TO_PC and not changed and not _orphan(proposal)


def known(store: MappingStore, accounts: Iterable[dict[str, Any]], prefix: str) -> Known:
    proposals = [proposal for state in State for proposal in store.in_state(state)]
    named = (company_of(str(a.get("PartnerAccountIdentifier") or ""), prefix) for a in accounts)
    excluded = {p.source for p in proposals if _excludes(p)} | {c for c in named if c}
    orphans = tuple(p.source for p in proposals if _orphan(p))
    return Known(frozenset(excluded), orphans)


async def payloads_of(
    client: ToolCaller, companies: Sequence[Ref], prefix: str
) -> list[AccountPayload | None]:
    """What to send for each company; ``None`` for a company unreadable or without a name."""
    limit = asyncio.Semaphore(CONCURRENCY)

    async def one(company: Ref) -> AccountPayload | None:
        async with limit:
            try:
                facts = await company_facts(client, company)
            except BoondReadError:
                return None
        return AccountPayload.of(company, facts, prefix)

    return list(await asyncio.gather(*(one(company) for company in companies)))


@dataclass
class PushProposals:
    batches: list[str] = field(default_factory=list)
    """Boond actions of the batches posted."""
    proposed: int = 0
    skipped: int = 0
    """Companies unreadable or without a name."""


async def _propose_batch(
    store: MappingStore,
    queue: BoondReviewQueue,
    batch: Sequence[AccountPayload],
    validator: Ref,
    catalog: str,
) -> tuple[Ref | None, list[AccountPayload]]:
    """Post one batch; return its Boond action and the companies it holds."""
    kept = []
    for payload in batch:
        subject = Subject(payload.company, Action.ACCOUNT_TO_PC)
        await asyncio.to_thread(store.propose, subject, payload.version)
        current = await asyncio.to_thread(store.get, subject)
        if (
            current is not None
            and current.version == payload.version
            and current.state is State.PROPOSED
            and current.review is None
        ):
            kept.append(payload)
    if not kept:
        return None, []
    action = await queue.post_batch(
        Anchor(validator), batch_lines(kept, catalog), confirmation=False
    )
    for payload in kept:
        subject = Subject(payload.company, Action.ACCOUNT_TO_PC)
        try:
            await asyncio.to_thread(store.attach_review, subject, payload.version, action)
        except TransitionRefused:
            continue  # another run has just posted it
    return action, kept


async def propose_batches(
    store: MappingStore,
    queue: BoondReviewQueue,
    reader: PartnerCentralReader,
    settings: Settings,
    validator: Ref | None,
) -> PushProposals:
    """Propose in Boond, by batch, the companies to send to Partner Central."""
    done = PushProposals()
    if not settings.push_company_states:
        return done
    if validator is None:
        raise ReviewError("aucune ressource Boond n'est désignée pour valider les lots")
    name = settings.accounts_flag
    flag = await flag_id(queue.client, name) if name else None
    companies = await companies_in_states(queue.client, settings.push_company_states, flag)
    accounts = await asyncio.to_thread(reader.list_customer_accounts)
    found = await asyncio.to_thread(known, store, accounts, settings.account_prefix)
    wanted = settings.push_batch_size * settings.push_batches_per_run
    candidates = [*found.orphans, *(c for c in companies if c not in found.excluded)]
    payloads = await payloads_of(
        queue.client, list(dict.fromkeys(candidates))[:wanted], settings.account_prefix
    )
    ready = [payload for payload in payloads if payload is not None]
    done.skipped = len(payloads) - len(ready)
    size = settings.push_batch_size
    for start in range(0, len(ready), size):
        action, kept = await _propose_batch(
            store, queue, ready[start : start + size], validator, reader.catalog
        )
        if action is not None:
            done.batches.append(action.key)
        done.proposed += len(kept)
    return done
