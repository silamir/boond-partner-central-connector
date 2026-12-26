"""Boond companies sent to Partner Central as customer accounts, in batches.

**What is sent.** The Boond companies in the states of ``Settings.push_company_states``
(Prospect and Client, for example), within the scope flag if there is one
(``Settings.accounts_flag``), that Partner Central does not know yet: no customer account
names them (``Settings.account_prefix``), and no link or proposal is recorded for them. Each
one becomes a customer account with its name, its website, its country, and the partner
identifier ``BOOND-CSOC<id>``. AWS then matches it with its customers and enriches it
(``boond_partner_central.enrichment_tracking``).

**Two validations, per batch.**

1. ``propose_batches`` groups up to ``Settings.push_batch_size`` companies in one Boond
    action flagged « ACE à valider ». One decision covers the whole batch; each company keeps
    its own proposal in the table (``account_to_pc``), and a refused batch is not proposed
    again.
2. Once the batch is validated, ``request_confirmations`` posts a second action, flagged
    « ACE à confirmer », that lists exactly the customer accounts to create.
3. After « ACE confirmé », ``write_confirmed`` creates them with ``CreateCustomerAccount``
    and reports the result in Boond.

The AWS Partner Central agent cannot create customer accounts: the second validation is given
in Boond, and the write is a direct call to the Selling API (``Confirmation.direct``), with an
idempotency token.

**What is written is what was validated.** The version of a proposal is a fingerprint of the
fields sent. Before each step the company is read again in Boond: a company changed since its
validation is not sent (``SOURCE_CHANGED``), and comes back in a later batch with its new
values. The table keeps the identifiers and this fingerprint only, never the company's name.
"""

import asyncio
import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

from botocore.exceptions import ClientError
from mcp.shared.exceptions import MCPError

from boond_partner_central.account_sources import flag_id
from boond_partner_central.ace_draft import website_url
from boond_partner_central.boond_companies import company_facts
from boond_partner_central.boond_records import BoondReadError, call
from boond_partner_central.customer_accounts import company_of, partner_account_id
from boond_partner_central.mappings import (
    Action,
    Confirmation,
    MappingStore,
    Proposal,
    Ref,
    State,
    Subject,
    TransitionRefused,
    boond,
    partner_central,
)
from boond_partner_central.matching import CompanyFacts
from boond_partner_central.partner_central_reader import PartnerCentralReader
from boond_partner_central.review_queue import (
    CONFIRMED_FLAG,
    PENDING_FLAG,
    REFUSED_FLAG,
    TITLES,
    TO_CONFIRM_FLAG,
    VALIDATED_FLAG,
    Anchor,
    BoondReviewQueue,
    ReviewError,
    ToolCaller,
    Verdict,
)
from boond_partner_central.settings import Settings

if TYPE_CHECKING:
    from types_boto3_partnercentral_selling import PartnerCentralSellingAPIClient

SOURCE_CHANGED: Final = "source_changed"
"""Error of a company changed in Boond since its validation: proposed again later."""
UNREADABLE: Final = "company_unreadable"
"""Error of a company that Boond no longer returns (deleted since)."""
RETRIED_ERRORS: Final = frozenset({"ThrottlingException", "InternalServerException"})
"""Partner Central errors after which the write is tried again by the next run."""

PAGE_SIZE: Final = 500
MAX_PAGES: Final = 40
MAX_NAME: Final = 120
CONCURRENCY: Final = 4
TITLE: Final = TITLES[Action.ACCOUNT_TO_PC]

_ROW: Final = re.compile(r"^\[#(\d+)\]", re.MULTILINE)
_TOTAL: Final = re.compile(r"Total: (\d+)")
_TRUNCATED: Final = "Résultats tronqués"
_COUNTRY: Final = re.compile(r"[A-Z]{2}")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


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


def confirmation_lines(payloads: Sequence[AccountPayload], catalog: str) -> list[str]:
    """Text of the second validation: exactly what will be written."""
    return [
        f"Co-sell AWS · {TITLE} · à confirmer",
        f"Validation n° 2 : voici exactement les {len(payloads)} comptes clients qui seront "
        "créés dans Partner Central.",
        "",
        *(payload.write_line(catalog) for payload in payloads),
        "",
        f"Pour confirmer, remplacez le flag « {TO_CONFIRM_FLAG} » de cette action par "
        f"« {CONFIRMED_FLAG} » : l'agent créera exactement ces comptes. Sinon, posez "
        f"« {REFUSED_FLAG} » et écrivez le motif dans cette action.",
    ]


class CustomerAccountWriter:
    """Creation of customer accounts with the Selling API, after both validations."""

    def __init__(self, selling: "PartnerCentralSellingAPIClient", catalog: str) -> None:
        self._selling = selling
        self.catalog = catalog

    def create(self, payload: AccountPayload) -> str:
        """Create the customer account of ``payload``; return its identifier."""
        response = self._selling.create_customer_account(
            **payload.request(self.catalog), ClientToken=payload.client_token
        )
        return str(response["Id"])


# ---- Candidates ----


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


def known(store: MappingStore, accounts: Iterable[dict[str, Any]], prefix: str) -> Known:
    excluded: set[Ref] = set()
    orphans: list[Ref] = []
    for state in State:
        for proposal in store.in_state(state):
            if proposal.subject.action is Action.ACCOUNT_MAPPING and state is State.WRITTEN:
                excluded.add(proposal.source)
            if proposal.subject.action is not Action.ACCOUNT_TO_PC:
                continue
            if state is State.PROPOSED and proposal.review is None:
                orphans.append(proposal.source)
            elif not (state is State.ERROR and proposal.error_code == SOURCE_CHANGED):
                excluded.add(proposal.source)
    for account in accounts:
        company = company_of(str(account.get("PartnerAccountIdentifier") or ""), prefix)
        if company is not None:
            excluded.add(company)
    return Known(frozenset(excluded), tuple(orphans))


async def _payloads(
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


# ---- First validation: batches ----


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
    payloads = await _payloads(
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


# ---- Second validation and write ----


def _by_action(
    proposals: Iterable[Proposal], action_of: Callable[[Proposal], Ref | None]
) -> dict[Ref, list[Proposal]]:
    grouped: dict[Ref, list[Proposal]] = defaultdict(list)
    for proposal in proposals:
        action = action_of(proposal)
        if proposal.subject.action is Action.ACCOUNT_TO_PC and action is not None:
            grouped[action].append(proposal)
    return grouped


def _confirmation_of(proposal: Proposal) -> Ref | None:
    confirmation = proposal.confirmation
    return confirmation.action if confirmation is not None and confirmation.direct else None


async def _current(
    store: MappingStore, queue: BoondReviewQueue, proposal: Proposal, prefix: str
) -> AccountPayload | None:
    """What to send now, if it is still what was validated; otherwise the proposal errs."""
    try:
        facts = await company_facts(queue.client, proposal.source)
    except BoondReadError:
        await asyncio.to_thread(store.mark_error, proposal.subject, proposal.version, UNREADABLE)
        return None
    payload = AccountPayload.of(proposal.source, facts, prefix)
    if payload is None or payload.version != proposal.version:
        await asyncio.to_thread(
            store.mark_error, proposal.subject, proposal.version, SOURCE_CHANGED
        )
        return None
    return payload


@dataclass
class PushConfirmations:
    posted: list[str] = field(default_factory=list)
    """Boond confirmation actions posted."""
    changed: int = 0
    """Companies changed or deleted in Boond since their validation: not sent."""


async def request_confirmations(
    store: MappingStore,
    queue: BoondReviewQueue,
    settings: Settings,
    validator: Ref | None,
    catalog: str,
    clock: Callable[[], str] = _now,
) -> PushConfirmations:
    """Post, for each validated batch, the exact list of accounts to create."""
    done = PushConfirmations()
    validated = await asyncio.to_thread(lambda: list(store.in_state(State.VALIDATED)))
    batches = _by_action(validated, lambda proposal: proposal.review)
    if not batches:
        return done
    if validator is None:
        raise ReviewError("aucune ressource Boond n'est désignée pour valider les lots")
    for proposals in batches.values():
        ready: list[tuple[Proposal, AccountPayload]] = []
        for proposal in proposals:
            payload = await _current(store, queue, proposal, settings.account_prefix)
            if payload is None:
                done.changed += 1
                continue
            ready.append((proposal, payload))
        if not ready:
            continue
        lines = confirmation_lines([payload for _, payload in ready], catalog)
        action = await queue.post_batch(Anchor(validator), lines, confirmation=True)
        confirmation = Confirmation(action, None, (), clock())
        for proposal, _ in ready:
            await asyncio.to_thread(
                store.await_confirmation, proposal.subject, proposal.version, confirmation
            )
        done.posted.append(action.key)
    return done


@dataclass
class PushWrites:
    written: list[str] = field(default_factory=list)
    """Customer accounts created in Partner Central."""
    refused: int = 0
    pending: int = 0
    failed: list[str] = field(default_factory=list)
    """Companies whose creation Partner Central refused, with the error code."""
    retried: int = 0
    """Creations to try again on the next run (Partner Central busy)."""
    changed: int = 0


WRITE_ERRORS = (ReviewError, MCPError, ValueError)
"""Failures to report a batch in Boond: the accounts stay created."""


async def _write(
    store: MappingStore,
    queue: BoondReviewQueue,
    writer: CustomerAccountWriter,
    proposal: Proposal,
    prefix: str,
    done: PushWrites,
) -> str | None:
    """Create one account; return the line of the report."""
    payload = await _current(store, queue, proposal, prefix)
    if payload is None:
        done.changed += 1
        return f"- Société Boond {proposal.source.id} : modifiée dans Boond, non envoyée."
    try:
        created = await asyncio.to_thread(writer.create, payload)
    except ClientError as error:
        code = error.response["Error"]["Code"]
        if code in RETRIED_ERRORS:
            done.retried += 1
            return None
        await asyncio.to_thread(store.mark_error, proposal.subject, proposal.version, code)
        done.failed.append(f"{proposal.source.key} {code}")
        return f"- Société Boond {proposal.source.id} : refusée par Partner Central ({code})."
    account = partner_central("account", created)
    await asyncio.to_thread(store.mark_written, proposal.subject, proposal.version, account)
    done.written.append(account.key)
    return f"- Société Boond {proposal.source.id} → compte client {created}"


async def write_confirmed(
    store: MappingStore,
    queue: BoondReviewQueue,
    writer: CustomerAccountWriter,
    settings: Settings,
    validator: Ref | None,
) -> PushWrites:
    """Create the accounts of each batch confirmed in Boond, and report them there."""
    done = PushWrites()
    waiting = await asyncio.to_thread(lambda: list(store.in_state(State.CONFIRMING)))
    batches = _by_action(waiting, _confirmation_of)
    verdicts = await queue.verdicts(batches, confirmation=True)
    closing: list[Ref] = []
    for action, proposals in batches.items():
        verdict = verdicts.get(action, Verdict.PENDING)
        if verdict is Verdict.PENDING:
            done.pending += len(proposals)
            continue
        closing.append(action)
        if verdict is Verdict.REFUSED:
            for proposal in proposals:
                actor = f"boond:action:{action.id}"
                try:
                    await asyncio.to_thread(store.refuse, proposal.subject, proposal.version, actor)
                except TransitionRefused:
                    continue  # changed since it was read
                done.refused += 1
            continue
        lines = [
            await _write(store, queue, writer, proposal, settings.account_prefix, done)
            for proposal in proposals
        ]
        await _report(queue, validator, writer.catalog, [line for line in lines if line])
    await queue.close(closing, confirmation=True)
    return done


async def _report(
    queue: BoondReviewQueue, validator: Ref | None, catalog: str, lines: list[str]
) -> None:
    if not lines or validator is None:
        return
    text = [
        f"Co-sell AWS · {TITLE} · résultat",
        f"Comptes clients créés dans Partner Central (catalog {catalog}) après vos deux "
        "validations. AWS les rapproche de ses clients ; leur enrichissement arrivera en "
        "note datée sur chaque société.",
        "",
        *lines,
    ]
    try:
        await queue.post_report(Anchor(validator), text)
    except WRITE_ERRORS:
        return
