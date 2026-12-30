"""Partner Central leads and their AWS enrichment.

A lead is a Partner Central engagement with a ``Lead`` context: customer, contact, use case
and need. AWS adds a ``ProspectingResult`` context on its own (scores, eligible programs,
account profile), and sometimes ``Insights`` on the lead (readiness, recommended channel).
Leads sent by AWS first arrive as invitations (``LeadInvitation``): they become engagements
once accepted in Partner Central.

**Incremental resumption.** The table serves as a cursor: a lead already linked to a Boond
company, or whose creation has been decided, is not read again. A proposed lead awaiting the
salesperson is read again only if it has changed since (the engagement's modification date).
A run therefore resumes where the previous one stopped, from the most recently modified leads
to the oldest, without reading again the details of leads already handled.

**Recommended motion.** It follows from the AWS enrichment, through fixed rules
(``Lead.motion``): the ``Partner-Led Sales Motion`` program first, then a high solution or
readiness score, then a high Marketplace score; otherwise, the lead is to be qualified.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

from boond_partner_central.aws_labels import CHANNELS, SEGMENTS, in_words
from boond_partner_central.mappings import (
    Action,
    MappingStore,
    Ref,
    State,
    Subject,
    partner_central,
)
from boond_partner_central.matching import CompanyFacts, Person

LEAD_CONTEXT: Final = "Lead"
PROSPECTING_CONTEXT: Final = "ProspectingResult"
PARTNER_LED_PROGRAM: Final = "Partner-Led Sales Motion"
HIGH: Final = "high"

DAYS: Final = {
    "MONDAY": "lundi",
    "TUESDAY": "mardi",
    "WEDNESDAY": "mercredi",
    "THURSDAY": "jeudi",
    "FRIDAY": "vendredi",
    "SATURDAY": "samedi",
    "SUNDAY": "dimanche",
}


class Motion(StrEnum):
    PARTNER_LED = "partner_led"
    CO_SELL = "co_sell"
    MARKETPLACE = "marketplace"
    NURTURE = "nurture"


MOTION_LABELS: Final = {
    Motion.PARTNER_LED: (
        "Vente menée par le partenaire avec l'appui d'AWS (programme Partner-Led Sales Motion)"
    ),
    Motion.CO_SELL: "Co-vente avec AWS : qualifier vite, puis déclarer l'opportunité dans ACE",
    Motion.MARKETPLACE: "Proposer l'offre par AWS Marketplace",
    Motion.NURTURE: "À qualifier : premier contact, sans engagement d'AWS pour l'instant",
}


def _text(data: Mapping[str, Any], name: str) -> str:
    value = data.get(name)
    return "" if value is None else str(value).strip()


def _payload(engagement: Mapping[str, Any], context_type: str) -> Mapping[str, Any]:
    for context in engagement.get("Contexts") or []:
        if context.get("Type") == context_type:
            payload: Mapping[str, Any] = (context.get("Payload") or {}).get(context_type) or {}
            return payload
    return {}


@dataclass(frozen=True)
class LeadContact:
    first_name: str
    last_name: str
    email: str
    title: str = ""
    phone: str = ""

    @property
    def person(self) -> Person:
        return Person(self.first_name, self.last_name, self.email)


@dataclass(frozen=True)
class Enrichment:
    """What AWS adds to the lead; any field may be missing."""

    solution_score: str = ""
    marketplace_score: str = ""
    readiness_score: str = ""
    programs: tuple[str, ...] = ()
    segment: str = ""
    company_size: str = ""
    sub_industry: str = ""
    solution_category: str = ""
    channel: str = ""
    windows: tuple[str, ...] = ()

    @classmethod
    def from_payloads(cls, lead: Mapping[str, Any], prospecting: Mapping[str, Any]) -> "Enrichment":
        aws = prospecting.get("Aws") or {}
        customer, insights = aws.get("Customer") or {}, aws.get("Insights") or {}
        lead_insights = lead.get("Insights") or {}
        channel = lead_insights.get("ChannelRecommendation") or {}
        windows = tuple(
            f"{DAYS.get(_text(w, 'Day'), _text(w, 'Day'))} "
            f"{_text(w, 'StartTimeUtc')} à {_text(w, 'EndTimeUtc')} UTC"
            for w in channel.get("BestOutreachWindows") or []
        )
        return cls(
            solution_score=_text(insights, "SolutionScore"),
            marketplace_score=_text(insights, "MarketplaceEngagementScore"),
            readiness_score=_text(lead_insights, "LeadReadinessScore"),
            programs=tuple(str(p) for p in customer.get("EligiblePrograms") or []),
            segment=_text(customer, "Segment"),
            company_size=_text(customer, "CompanySize"),
            sub_industry=_text(customer, "SubIndustry"),
            solution_category=_text(insights, "SolutionCategory"),
            channel=_text(channel, "RecommendedChannel"),
            windows=windows,
        )

    @property
    def empty(self) -> bool:
        return self == Enrichment()

    def lines(self) -> list[str]:
        scores = [
            f"{label} {value}"
            for label, value in (
                ("solution", self.solution_score),
                ("Marketplace", self.marketplace_score),
                ("maturité du lead", self.readiness_score),
            )
            if value
        ]
        lines = [
            f"Scores AWS : {', '.join(scores)}" if scores else "",
            f"Programmes éligibles : {', '.join(self.programs)}" if self.programs else "",
            f"Catégorie de solution : {self.solution_category}" if self.solution_category else "",
            _joined(
                "Profil du compte",
                [in_words(SEGMENTS, self.segment), self.company_size, self.sub_industry],
            ),
            f"Canal recommandé par AWS : {in_words(CHANNELS, self.channel)}"
            if self.channel
            else "",
            f"Créneaux de contact : {', '.join(self.windows)}" if self.windows else "",
        ]
        return [line for line in lines if line] or ["Enrichissement AWS : aucun pour ce lead"]


def _joined(label: str, values: Iterable[str]) -> str:
    kept = [value for value in values if value]
    return f"{label} : {', '.join(kept)}" if kept else ""


def _latest_interaction(lead: Mapping[str, Any]) -> Mapping[str, Any]:
    interactions: list[Mapping[str, Any]] = list(lead.get("Interactions") or [])
    if not interactions:
        return {}
    return max(interactions, key=lambda item: _text(item, "InteractionDate"))


def _contact(interactions: Iterable[Mapping[str, Any]]) -> LeadContact | None:
    for interaction in sorted(
        interactions, key=lambda item: _text(item, "InteractionDate"), reverse=True
    ):
        person = interaction.get("Contact") or {}
        first, last = _text(person, "FirstName"), _text(person, "LastName")
        if first or last:
            return LeadContact(
                first_name=first,
                last_name=last,
                email=_text(person, "Email").lower(),
                title=_text(person, "BusinessTitle"),
                phone=_text(person, "Phone"),
            )
    return None


@dataclass(frozen=True)
class Lead:
    """A Partner Central lead, as the agent proposes it and then writes it to Boond."""

    ref: Ref
    version: str
    company: str
    website: str = ""
    industry: str = ""
    city: str = ""
    postal_code: str = ""
    country: str = ""
    """Two-letter ISO code."""
    segment: str = ""
    aws_maturity: str = ""
    contact: LeadContact | None = None
    use_case: str = ""
    business_problem: str = ""
    source: str = ""
    qualification: str = ""
    enrichment: Enrichment = Enrichment()
    source_id: str = ""
    """Identifier given by whoever created it (``boond_partner_central.prospect_draft``)."""
    prospected: bool = False
    """AWS has answered, even with an empty enrichment."""

    @classmethod
    def from_engagement(cls, engagement: Mapping[str, Any]) -> "Lead":
        lead = _payload(engagement, LEAD_CONTEXT)
        customer = lead.get("Customer") or {}
        address = customer.get("Address") or {}
        latest = _latest_interaction(lead)
        return cls(
            ref=partner_central("lead", _text(engagement, "Id")),
            version=version_of(engagement),
            company=_text(customer, "CompanyName") or _text(engagement, "Title"),
            website=_text(customer, "WebsiteUrl"),
            industry=_text(customer, "Industry"),
            city=_text(address, "City"),
            postal_code=_text(address, "PostalCode"),
            country=_text(address, "CountryCode").upper(),
            segment=_text(customer, "MarketSegment"),
            aws_maturity=_text(customer, "AwsMaturity"),
            contact=_contact(lead.get("Interactions") or []),
            use_case=_text(latest, "Usecase"),
            business_problem=_text(latest, "BusinessProblem"),
            source=_text(latest, "SourceName") or _text(latest, "SourceType"),
            qualification=_text(lead, "QualificationStatus"),
            enrichment=Enrichment.from_payloads(lead, _payload(engagement, PROSPECTING_CONTEXT)),
            source_id=_text(latest, "SourceId"),
            prospected=any(
                context.get("Type") == PROSPECTING_CONTEXT
                for context in engagement.get("Contexts") or []
            ),
        )

    @property
    def facts(self) -> CompanyFacts:
        emails = (self.contact.email,) if self.contact and self.contact.email else ()
        return CompanyFacts(self.company, self.website, emails, country=self.country)

    @property
    def motion(self) -> Motion:
        found = self.enrichment
        if PARTNER_LED_PROGRAM in found.programs:
            return Motion.PARTNER_LED
        if HIGH in (found.solution_score.lower(), found.readiness_score.lower()):
            return Motion.CO_SELL
        if found.marketplace_score.lower() == HIGH:
            return Motion.MARKETPLACE
        return Motion.NURTURE

    def lines(self) -> list[str]:
        """Return the lead for the salesperson: customer, contact, need, enrichment, motion."""
        contact = self.contact
        lines = [
            f"Lead Partner Central {self.ref.id}" + (f" ({self.source})" if self.source else ""),
            _joined(
                "Société",
                [
                    self.company,
                    self.website,
                    " ".join(v for v in (self.postal_code, self.city) if v),
                    self.country,
                ],
            ),
            _joined(
                "Secteur",
                [
                    self.industry,
                    f"segment {self.segment}" if self.segment else "",
                    f"maturité AWS {self.aws_maturity}" if self.aws_maturity else "",
                ],
            ),
            _joined(
                "Contact",
                [
                    f"{contact.first_name} {contact.last_name}".strip(),
                    contact.title,
                    contact.email,
                    contact.phone,
                ],
            )
            if contact
            else "Contact : aucun dans le lead",
            f"Cas d'usage : {self.use_case}" if self.use_case else "",
            f"Besoin : {self.business_problem}" if self.business_problem else "",
            f"Qualification : {self.qualification}" if self.qualification else "",
            *self.enrichment.lines(),
            f"Motion recommandée : {MOTION_LABELS[self.motion]}",
        ]
        return [line for line in lines if line]


def version_of(engagement: Mapping[str, Any]) -> str:
    """Return a lead's version: its modification date, otherwise its creation date."""
    return _text(engagement, "ModifiedAt") or _text(engagement, "CreatedAt")


@dataclass(frozen=True)
class LeadCandidate:
    """Lead to propose in Boond."""

    lead: Ref
    version: str
    pending_version: str | None = None
    """Version of a proposal awaiting the salesperson, when the lead has changed since."""


def unhandled_leads(
    store: MappingStore, summaries: Iterable[Mapping[str, Any]], limit: int
) -> list[LeadCandidate]:
    """Return the leads with no Boond company and no decision, most recently modified first."""
    ordered = sorted(summaries, key=version_of, reverse=True)
    kept: list[LeadCandidate] = []
    for summary in ordered:
        if len(kept) >= limit:
            break
        lead, version = partner_central("lead", _text(summary, "Id")), version_of(summary)
        if store.links_of(lead):
            continue
        proposal = store.get(Subject(lead, Action.LEAD_TO_BOOND))
        if proposal is None:
            kept.append(LeadCandidate(lead, version))
        elif proposal.state is State.PROPOSED and proposal.version != version:
            kept.append(LeadCandidate(lead, version, pending_version=proposal.version))
    return kept
