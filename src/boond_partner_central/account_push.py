"""Second validation and write of the customer accounts sent from Boond, by batch.

The batches come from ``boond_partner_central.account_batches`` (what is sent, and the first
validation).

1. Once a batch is validated, ``request_confirmations`` reads each company again and posts a
    second action, flagged « ACE à confirmer », that lists exactly the customer accounts to
    create.
2. After « ACE confirmé », ``write_confirmed`` creates them with ``CreateCustomerAccount``
    and reports the result in Boond.

The AWS Partner Central agent cannot create customer accounts: the second validation is given
in Boond, and the write is a direct call to the Selling API (``Confirmation.direct``), with an
idempotency token.

**What is written is what was validated.** Before each step the company is read again in
Boond: a company changed since its validation is not sent (``SOURCE_CHANGED``), and comes
back in a later batch with its new values.
"""

import asyncio
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

from botocore.exceptions import ClientError
from mcp.shared.exceptions import MCPError

from boond_partner_central.account_batches import SOURCE_CHANGED, AccountPayload
from boond_partner_central.boond_companies import company_facts
from boond_partner_central.boond_records import BoondReadError
from boond_partner_central.mappings import (
    Action,
    Confirmation,
    MappingStore,
    Proposal,
    Ref,
    State,
    TransitionRefused,
    partner_central,
)
from boond_partner_central.review_queue import (
    Anchor,
    BoondReviewQueue,
    ReviewError,
    Verdict,
)
from boond_partner_central.settings import Settings
from boond_partner_central.texts import DEFAULT_TEXTS, Texts

if TYPE_CHECKING:
    from types_boto3_partnercentral_selling import PartnerCentralSellingAPIClient

UNREADABLE: Final = "company_unreadable"
"""Error of a company that Boond no longer returns (deleted since)."""
RETRIED_ERRORS: Final = frozenset({"ThrottlingException", "InternalServerException"})
"""Partner Central errors after which the write is tried again by the next run."""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def confirmation_lines(
    payloads: Sequence[AccountPayload], catalog: str, texts: Texts = DEFAULT_TEXTS
) -> list[str]:
    """Text of the second validation: exactly what will be written."""
    return [
        texts.fill(texts.confirmation_heading, title=texts.title_batch),
        texts.fill(texts.batch_confirmation, count=len(payloads)),
        "",
        *(payload.write_line(catalog) for payload in payloads),
        "",
        texts.fill(texts.batch_confirm),
    ]


class CustomerAccountWriter:
    """Writes of customer accounts with the Selling API: creation and update."""

    def __init__(self, selling: "PartnerCentralSellingAPIClient", catalog: str) -> None:
        self._selling = selling
        self.catalog = catalog

    def create(self, payload: AccountPayload) -> str:
        """Create the customer account of ``payload``; return its identifier."""
        response = self._selling.create_customer_account(
            **payload.request(self.catalog), ClientToken=payload.client_token
        )
        return str(response["Id"])

    def update(self, account: Ref, values: Mapping[str, str]) -> bool:
        """Set ``name``, ``website`` or ``country`` of an account, and keep the rest.

        Return ``False`` if the account changed between the reading and the write: the next
        run reads it again.
        """
        key = {"Catalog": self.catalog, "Identifier": account.id}
        current: dict[str, Any] = dict(self._selling.get_customer_account(**key))
        details = {k: v for k, v in (current.get("Account") or {}).items() if v}
        if "name" in values:
            details["CompanyName"] = values["name"]
        if "website" in values:
            details["WebsiteUrl"] = values["website"]
            details.pop("Domain", None)  # it named the previous website
        address = details.get("Address") or {}
        if "country" in values and address.get("CountryCode") != values["country"]:
            details["Address"] = {"CountryCode": values["country"]}  # the city was elsewhere
        request: dict[str, Any] = {
            **key,
            "Account": details,
            "LastModifiedDate": current.get("LastModifiedDate") or current["CreatedDate"],
        }
        if current.get("PartnerAccountIdentifier"):
            request["PartnerAccountIdentifier"] = current["PartnerAccountIdentifier"]
        try:
            self._selling.update_customer_account(**request)
        except ClientError as error:
            if error.response["Error"]["Code"] == "ConflictException":
                return False
            raise
        return True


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


async def _ready(
    store: MappingStore, queue: BoondReviewQueue, proposals: list[Proposal], prefix: str
) -> list[tuple[Proposal, AccountPayload]]:
    """The proposals of a batch whose company is still what was validated."""
    found = [(proposal, await _current(store, queue, proposal, prefix)) for proposal in proposals]
    return [(proposal, payload) for proposal, payload in found if payload is not None]


async def request_confirmations(
    store: MappingStore,
    queue: BoondReviewQueue,
    settings: Settings,
    validator: Ref | None,
    catalog: str,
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
        ready = await _ready(store, queue, proposals, settings.account_prefix)
        done.changed += len(proposals) - len(ready)
        if not ready:
            continue
        lines = confirmation_lines([payload for _, payload in ready], catalog, queue.texts)
        action = await queue.post_batch(Anchor(validator), lines, confirmation=True)
        confirmation = Confirmation(action, "", (), _now())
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


@dataclass
class _Writes:
    """One run of ``write_confirmed``: where to write and what was done."""

    store: MappingStore
    queue: BoondReviewQueue
    writer: CustomerAccountWriter
    prefix: str
    done: PushWrites = field(default_factory=PushWrites)

    async def refuse(self, action: Ref, proposals: Iterable[Proposal]) -> None:
        for proposal in proposals:
            actor = f"boond:action:{action.id}"
            try:
                await asyncio.to_thread(
                    self.store.refuse, proposal.subject, proposal.version, actor
                )
            except TransitionRefused:
                continue  # changed since it was read
            self.done.refused += 1

    async def write(self, proposal: Proposal) -> str | None:
        """Create one account; return the line of the report."""
        texts, company = self.queue.texts, proposal.source.id
        payload = await _current(self.store, self.queue, proposal, self.prefix)
        if payload is None:
            self.done.changed += 1
            return texts.fill(texts.batch_changed, company=company)
        try:
            created = await asyncio.to_thread(self.writer.create, payload)
        except ClientError as error:
            return await self._failed(proposal, error.response["Error"]["Code"])
        account = partner_central("account", created)
        await asyncio.to_thread(
            self.store.mark_written, proposal.subject, proposal.version, account
        )
        self.done.written.append(account.key)
        return texts.fill(texts.batch_created, company=company, account=created)

    async def _failed(self, proposal: Proposal, code: str) -> str | None:
        if code in RETRIED_ERRORS:
            self.done.retried += 1
            return None
        await asyncio.to_thread(self.store.mark_error, proposal.subject, proposal.version, code)
        self.done.failed.append(f"{proposal.source.key} {code}")
        texts = self.queue.texts
        return texts.fill(texts.batch_failed, company=proposal.source.id, code=code)


async def write_confirmed(
    store: MappingStore,
    queue: BoondReviewQueue,
    writer: CustomerAccountWriter,
    settings: Settings,
    validator: Ref | None,
) -> PushWrites:
    """Create the accounts of each batch confirmed in Boond, and report them there."""
    writes = _Writes(store, queue, writer, settings.account_prefix)
    waiting = await asyncio.to_thread(lambda: list(store.in_state(State.CONFIRMING)))
    batches = _by_action(waiting, _confirmation_of)
    verdicts = await queue.verdicts(batches, confirmation=True)
    decided = {
        a: verdicts[a] for a in batches if verdicts.get(a, Verdict.PENDING) is not Verdict.PENDING
    }
    writes.done.pending = sum(len(p) for a, p in batches.items() if a not in decided)
    for action, verdict in decided.items():
        if verdict is Verdict.REFUSED:
            await writes.refuse(action, batches[action])
            continue
        lines = [await writes.write(proposal) for proposal in batches[action]]
        await _report(queue, validator, writer.catalog, [line for line in lines if line])
    await queue.close(list(decided), confirmation=True)
    return writes.done


async def _report(
    queue: BoondReviewQueue, validator: Ref | None, catalog: str, lines: list[str]
) -> None:
    if not lines or validator is None:
        return
    texts = queue.texts
    text = [
        texts.fill(texts.batch_report_heading, title=texts.title_batch),
        texts.fill(texts.batch_report, catalog=catalog),
        "",
        *lines,
    ]
    try:
        await queue.post_report(Anchor(validator), text)
    except WRITE_ERRORS:
        return
