"""AWS invitations received and not answered yet, reported once in Boond.

AWS (or another partner) shares an opportunity, a lead or an account plan through an
engagement invitation. Until someone accepts it in Partner Central, it is not an ACE
opportunity nor a lead: no other flow of the agent sees it, and it expires.

``notify_invitations`` reads the pending invitations of the catalog, matches the customer of
each new one with a Boond company (``matching``) and, when the titles are close enough, with
one of its open opportunities, then posts an information action in Boond (no flag: the answer
is given in Partner Central, not in Boond) with the expiry date. With no company, the action
goes to the resource that validates for the deployment.

**Once.** The links and proposals table keeps, per invitation (``pk`` = its reference, ``sk``
= ``invitation``), the Boond objects it was matched with, its expiry date and the date of the
action: identifiers only. The post is reserved there first, for ``LEASE_SECONDS``, so two
runs do not report the same invitation; if Boond refuses the action, the next run tries again.

**Read only** in Partner Central: accepting or refusing stays with the salesperson.
"""

import asyncio
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from boond_partner_central import journal
from boond_partner_central.account_sources import (
    BoondOpportunity,
    Companies,
    Sources,
    flagged_companies,
    open_opportunities,
)
from boond_partner_central.boond_records import flag_id
from boond_partner_central.enrichment_tracking import NOTE_ERRORS
from boond_partner_central.mappings import (
    BY_PARTNER_CENTRAL_INDEX,
    LEASE_SECONDS,
    PARTITION_KEY,
    SORT_KEY,
    Ref,
    partner_central,
)
from boond_partner_central.matching import CompanyFacts, name_similarity
from boond_partner_central.review_queue import Anchor, BoondReviewQueue, ReviewError
from boond_partner_central.settings import Settings
from boond_partner_central.texts import DEFAULT_TEXTS, Texts

if TYPE_CHECKING:
    from types_boto3_dynamodb.service_resource import Table

INVITATION_KEY: Final = "invitation"
"""Sort key of an invitation reported in Boond."""
SAME_PROJECT: Final = 0.6
"""Similarity of titles from which an invitation is attached to a Boond opportunity."""
MAX_TEXT: Final = 500


def _text(data: Mapping[str, Any], key: str) -> str:
    value = data.get(key)
    return "" if value is None else " ".join(str(value).split())


@dataclass(frozen=True)
class Invitation:
    """A pending invitation, from ``GetEngagementInvitation``."""

    ref: Ref
    kind: str
    """``OpportunityInvitation``, ``LeadInvitation`` or ``AccountPlanningInvitation``."""
    title: str
    """Title of the project, else of the engagement."""
    customer: CompanyFacts
    sender: str
    expires: str
    """Expiry date (ISO 8601); empty if AWS gives none."""
    details: str = ""

    @classmethod
    def from_payload(cls, invitation: Mapping[str, Any]) -> "Invitation":
        kind = _text(invitation, "PayloadType")
        payload = (invitation.get("Payload") or {}).get(kind) or {}
        customer, project = payload.get("Customer") or {}, payload.get("Project") or {}
        details = _text(project, "BusinessProblem") or _text(invitation, "EngagementDescription")
        return cls(
            ref=partner_central("invitation", _text(invitation, "Id")),
            kind=kind,
            title=_text(project, "Title") or _text(invitation, "EngagementTitle"),
            customer=CompanyFacts(
                _text(customer, "CompanyName"),
                _text(customer, "WebsiteUrl"),
                country=_text(customer, "CountryCode"),
            ),
            sender=_text(invitation, "SenderCompanyName"),
            expires=_text(invitation, "ExpirationDate"),
            details=details if len(details) <= MAX_TEXT else details[: MAX_TEXT - 1] + "…",
        )

    @property
    def kind_label(self) -> str:
        return self._kind(DEFAULT_TEXTS)

    def _kind(self, texts: Texts) -> str:
        labels = {
            "OpportunityInvitation": texts.invitation_opportunity,
            "LeadInvitation": texts.invitation_lead,
            "AccountPlanningInvitation": texts.invitation_plan,
        }
        return labels.get(self.kind, self.kind)

    @property
    def deadline(self) -> str:
        """Expiry date as shown to the salesperson."""
        if not self.expires:
            return "date d'expiration inconnue"
        return f"{datetime.fromisoformat(self.expires):%d/%m/%Y}"

    def lines(
        self, company: Ref | None, opportunity: Ref | None, texts: Texts = DEFAULT_TEXTS
    ) -> list[str]:
        """Text of the Boond action: the invitation, its match, then what to do."""
        if company is None:
            match = texts.fill(texts.invitation_no_company)
        elif opportunity is None:
            match = texts.fill(texts.invitation_company, company=company.id)
        else:
            match = texts.fill(
                texts.invitation_near, company=company.id, opportunity=opportunity.id
            )
        described = [
            (texts.invitation_customer, self.customer.name),
            (texts.invitation_subject, self.title),
            (texts.invitation_context, self.details),
            (texts.invitation_sender, self.sender),
        ]
        return [
            texts.fill(texts.invitation_heading_dated, deadline=self.deadline)
            if self.expires
            else texts.fill(texts.invitation_heading),
            texts.fill(texts.invitation, invitation=self.ref.id, kind=self._kind(texts)),
            *(texts.fill(template, value=value) for template, value in described if value),
            match,
            "",
            texts.fill(texts.invitation_answer),
            "",
            texts.fill(texts.invitation_footer),
        ]


@dataclass(frozen=True)
class Notice:
    """An invitation reported in Boond, as the table keeps it."""

    ref: Ref
    company: Ref | None
    opportunity: Ref | None
    expires: str
    noted_at: str
    action: Ref


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class InvitationNotices:
    """Invitations already reported in Boond, in the links and proposals table."""

    def __init__(self, table: "Table", clock: Callable[[], str] = _now) -> None:
        self._table = table
        self._clock = clock

    def _update(self, ref: Ref, update: str, condition: str, values: dict[str, str]) -> bool:
        kwargs: dict[str, Any] = {"ExpressionAttributeValues": values} if values else {}
        try:
            self._table.update_item(
                Key={PARTITION_KEY: ref.key, SORT_KEY: INVITATION_KEY},
                UpdateExpression=update,
                ConditionExpression=condition,
                **kwargs,
            )
        except ClientError as error:
            if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise
        return True

    def claim(self, ref: Ref) -> bool:
        """Reserve the report of ``ref``; ``False`` if it is done or under way."""
        now = self._clock()
        until = datetime.fromisoformat(now) + timedelta(seconds=LEASE_SECONDS)
        return self._update(
            ref,
            "SET lease_until = :until",
            "attribute_not_exists(noted_at) "
            "AND (attribute_not_exists(lease_until) OR lease_until < :now)",
            {":until": until.isoformat(timespec="seconds"), ":now": now},
        )

    def release(self, ref: Ref) -> None:
        """Give up a report that Boond refused: the next run tries again."""
        self._update(ref, "REMOVE lease_until", "attribute_not_exists(noted_at)", {})

    def done(self, invitation: Invitation, matched: "Match", action: Ref) -> None:
        values = {
            ":now": self._clock(),
            ":action": action.key,
            ":expires": invitation.expires,
        }
        update = "SET noted_at = :now, review = :action, expires = :expires"
        for name, ref in (("company", matched.company), ("opportunity", matched.opportunity)):
            if ref is not None:
                update += f", {name} = :{name}"
                values[f":{name}"] = ref.key
        self._update(
            invitation.ref,
            f"{update} REMOVE lease_until",
            "attribute_not_exists(noted_at)",
            values,
        )

    def all(self) -> dict[Ref, Notice]:
        """Every invitation reported in Boond, answered or not."""
        kwargs: dict[str, Any] = {
            "IndexName": BY_PARTNER_CENTRAL_INDEX,
            "KeyConditionExpression": Key(SORT_KEY).eq(INVITATION_KEY),
        }
        found: dict[Ref, Notice] = {}
        while True:
            page = self._table.query(**kwargs)
            notices = (_notice(item) for item in page["Items"] if "noted_at" in item)
            found.update((notice.ref, notice) for notice in notices)
            if "LastEvaluatedKey" not in page:
                return found
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _notice(item: Mapping[str, Any]) -> Notice:
    company, opportunity = item.get("company"), item.get("opportunity")
    return Notice(
        ref=Ref.parse(item[PARTITION_KEY]),
        company=Ref.parse(company) if company else None,
        opportunity=Ref.parse(opportunity) if opportunity else None,
        expires=item["expires"],
        noted_at=item["noted_at"],
        action=Ref.parse(item["review"]),
    )


@dataclass(frozen=True)
class Match:
    """Boond objects an invitation most likely is about."""

    company: Ref | None = None
    opportunity: Ref | None = None


def closest(title: str, opportunities: Iterable[BoondOpportunity]) -> Ref | None:
    """Opportunity whose title is the closest to ``title``, if it is close enough."""
    scored = [(name_similarity(title, o.title), o.ref) for o in opportunities]
    best = max(scored, key=lambda item: item[0], default=(0.0, None))
    return best[1] if best[0] >= SAME_PROJECT else None


@dataclass
class InvitationNotes:
    """What a run did with the pending invitations."""

    pending: int = 0
    noted: list[str] = field(default_factory=list)
    unmatched: int = 0
    """Invitations reported to the validator, with no Boond company."""
    failed: list[str] = field(default_factory=list)
    """Actions refused by Boond: tried again by the next run."""


class _Matcher:
    """Boond companies and open opportunities in scope, read for the first new invitation."""

    def __init__(self, sources: Sources, settings: Settings) -> None:
        self._boond = sources.boond
        self._settings = settings
        self._companies = Companies(sources.boond, search_everywhere=settings.accounts_flag is None)
        self._opportunities: list[BoondOpportunity] = []

    async def load(self) -> None:
        name = self._settings.accounts_flag
        flag = await flag_id(self._boond, name) if name else None
        if flag is not None:
            await self._companies.add(await flagged_companies(self._boond, flag))
        self._opportunities = await open_opportunities(self._boond, self._settings, flag)

    async def match(self, invitation: Invitation) -> Match:
        if not invitation.customer.name:
            return Match()
        company = await self._companies.match(invitation.customer)
        if company is None:
            return Match()
        own = [o for o in self._opportunities if o.company == company]
        return Match(company, closest(invitation.title, own))


async def _anchor(queue: BoondReviewQueue, matched: Match, validator: Ref | None) -> Anchor:
    if matched.opportunity is not None:
        return Anchor(matched.opportunity)
    contact = await queue.contact_of(matched.company) if matched.company else None
    if contact is not None:
        return Anchor(contact, matched.company)
    if validator is None:
        raise ReviewError("aucune ressource Boond n'est désignée pour recevoir l'invitation")
    return Anchor(validator)


async def notify_invitations(
    sources: Sources, queue: BoondReviewQueue, settings: Settings, validator: Ref | None
) -> InvitationNotes:
    """Report in Boond the pending invitations that are not reported yet."""
    reader, notices = sources.partner_central, InvitationNotices(sources.store.table)
    summaries = await asyncio.to_thread(reader.list_pending_invitations)
    known = await asyncio.to_thread(notices.all)
    pending = [partner_central("invitation", str(summary["Id"])) for summary in summaries]
    notes = InvitationNotes(pending=len(pending))
    new = [ref for ref in pending if ref not in known]
    if not new:
        return notes
    matcher = _Matcher(sources, settings)
    await matcher.load()
    for ref in new:
        payload = await asyncio.to_thread(reader.get_invitation, ref.id)
        invitation = Invitation.from_payload(payload)
        matched = await matcher.match(invitation)
        if not await asyncio.to_thread(notices.claim, ref):
            continue  # another run is reporting it
        try:
            anchor = await _anchor(queue, matched, validator)
            lines = invitation.lines(matched.company, matched.opportunity)
            action = await queue.post_report(anchor, lines)
        except NOTE_ERRORS:
            await asyncio.to_thread(notices.release, ref)
            notes.failed.append(ref.key)
            continue
        await asyncio.to_thread(notices.done, invitation, matched, action)
        notes.noted.append(ref.key)
        notes.unmatched += matched.company is None
        journal.record(
            "invitation.noted",
            subject=ref.key,
            kind=invitation.kind,
            company=matched.company.key if matched.company else None,
            opportunity=matched.opportunity.key if matched.opportunity else None,
            action=action.key,
        )
    return notes
