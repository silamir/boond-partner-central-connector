"""Partner Central customer accounts and their AWS enrichment.

A customer account maps a company of the partner's records to an AWS customer (account
mapping). AWS matches it on its own, a few seconds after its creation: the account goes from
``PENDING`` to ``ENRICHED`` (AWS knows the customer and adds what it knows), to
``NO_MATCH_FOUND`` (AWS does not know it), or to ``ACTION_REQUIRED`` (the customer already has
another customer account, ``ExistingCustomerAccountArn``: to merge in Partner Central).

**Link with Boond.** The partner identifier of the account (``PartnerAccountIdentifier``) holds
the Boond reference of the company: ``BOOND-CSOC<id>`` by default (``Settings.account_prefix``).
It links an account to its Boond company with no matching. Partner Central does not check that
it is unique: two accounts may carry the same one.

**Enrichment.** Account planning qualification with AWS, eligible programs (Pioneer Credits,
Partner Greenfield Program, Partner-Led Sales Motion…), solution and Marketplace scores,
solution category, and the account profile (industry, segment, size, geography). Any field
may be missing. ``SearchCustomerAccounts`` names the qualification
``AccountPlanningQualification``, ``GetCustomerAccount`` ``CustomerAccountPlanningQualification``:
both are read.

**Tracking.** ``tracked`` gives the few values whose change is worth telling the salesperson
(status, qualification, scores, programs, category, segment), as labels. They are AWS codes
and scores, never customer data: the links and proposals table may keep them.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

from boond_partner_central.aws_labels import COUNTRY_NAMES, SEGMENTS, ZONES, in_words
from boond_partner_central.mappings import Ref, boond, partner_central
from boond_partner_central.matching import CompanyFacts

DEFAULT_PREFIX: Final = "BOOND-CSOC"
"""Partner identifier of an account, before the Boond company ID (``CSOC`` is Boond's own
prefix for a company reference)."""


class EnrichmentStatus(StrEnum):
    PENDING = "PENDING"
    ENRICHED = "ENRICHED"
    NO_MATCH_FOUND = "NO_MATCH_FOUND"
    ACTION_REQUIRED = "ACTION_REQUIRED"


STATUS_LABELS: Final[Mapping[str, str]] = {
    EnrichmentStatus.PENDING: "rapprochement en cours chez AWS",
    EnrichmentStatus.ENRICHED: "client reconnu par AWS",
    EnrichmentStatus.NO_MATCH_FOUND: "client inconnu d'AWS",
    EnrichmentStatus.ACTION_REQUIRED: "doublon d'un autre compte client",
}

QUALIFIED: Final = "QUALIFIED"
PLANNING_LABELS: Final[Mapping[str, str]] = {QUALIFIED: "éligible", "NOT_QUALIFIED": "non éligible"}
HIGH: Final = "High"


def _text(data: Mapping[str, Any], key: str) -> str:
    value = data.get(key)
    return "" if value is None else str(value).strip()


def score_label(value: str) -> str:
    """Score as shown to the salesperson: ``HIGH`` and ``High`` both give ``High``."""
    return value.strip().capitalize()


def _joined(label: str, values: Iterable[str]) -> str:
    kept = [value for value in values if value]
    return f"{label} : {', '.join(kept)}" if kept else ""


@dataclass(frozen=True)
class AccountEnrichment:
    """What AWS knows about the customer; any field may be missing."""

    planning: str = ""
    """Account planning qualification with AWS (``QUALIFIED``, ``NOT_QUALIFIED``)."""
    programs: tuple[str, ...] = ()
    solution_score: str = ""
    marketplace_score: str = ""
    solution_category: str = ""
    solution_sub_category: str = ""
    industry: str = ""
    sub_industry: str = ""
    segment: str = ""
    company_size: str = ""
    geo: str = ""
    country: str = ""

    @classmethod
    def from_payload(cls, enrichment: Mapping[str, Any] | None) -> "AccountEnrichment":
        """Enrichment of a ``SearchCustomerAccounts`` summary or of ``GetCustomerAccount``."""
        customer = (enrichment or {}).get("Customer") or {}
        insights = (enrichment or {}).get("Insights") or {}
        planning = _text(customer, "CustomerAccountPlanningQualification") or _text(
            customer, "AccountPlanningQualification"
        )
        return cls(
            planning=planning.upper(),
            programs=tuple(str(p) for p in customer.get("EligiblePrograms") or []),
            solution_score=score_label(_text(insights, "SolutionScore")),
            marketplace_score=score_label(_text(insights, "MarketplaceEngagementScore")),
            solution_category=_text(insights, "SolutionCategory"),
            solution_sub_category=_text(insights, "SolutionSubCategory"),
            industry=_text(customer, "Industry"),
            sub_industry=_text(customer, "SubIndustry"),
            segment=_text(customer, "Segment"),
            company_size=_text(customer, "CompanySize"),
            geo=_text(customer, "Geo"),
            country=_text(customer, "Country"),
        )

    @property
    def empty(self) -> bool:
        return self == AccountEnrichment()

    @property
    def planning_label(self) -> str:
        return PLANNING_LABELS.get(self.planning, self.planning)

    @property
    def promising(self) -> bool:
        """AWS sees potential: account planning, an eligible program, or a high solution score."""
        return self.planning == QUALIFIED or bool(self.programs) or self.solution_score == HIGH

    def reasons(self) -> list[str]:
        """Why the account is promising, in a few words."""
        found = []
        if self.planning == QUALIFIED:
            found.append("éligible au plan de compte avec AWS")
        if self.solution_score == HIGH:
            found.append("score de solution High")
        found += [f"programme {program}" for program in self.programs]
        return found

    def lines(self) -> list[str]:
        scores = [
            f"{label} {value}"
            for label, value in (
                ("solution", self.solution_score),
                ("Marketplace", self.marketplace_score),
            )
            if value
        ]
        category = self.solution_category
        if category and self.solution_sub_category:
            category = f"{category} ({self.solution_sub_category})"
        lines = [
            f"Plan de compte avec AWS : {self.planning_label}" if self.planning else "",
            f"Scores AWS : {', '.join(scores)}" if scores else "",
            f"Programmes éligibles : {', '.join(self.programs)}" if self.programs else "",
            f"Catégorie de solution : {category}" if category else "",
            _joined(
                "Profil du compte",
                [
                    self.industry,
                    self.sub_industry,
                    in_words(SEGMENTS, self.segment),
                    self.company_size,
                ],
            ),
            _joined(
                "Zone AWS",
                [in_words(ZONES, self.geo), in_words(COUNTRY_NAMES, self.country)],
            ),
        ]
        return [line for line in lines if line] or ["Enrichissement AWS : aucun pour ce compte"]


def _last_segment(arn: str) -> str:
    return arn.rsplit("/", 1)[-1] if arn else ""


@dataclass(frozen=True)
class CustomerAccount:
    """A Partner Central customer account, from a search summary or ``GetCustomerAccount``."""

    ref: Ref
    version: str
    """Last modification date, in ISO 8601."""
    status: str
    partner_id: str
    company: str
    website: str = ""
    domain: str = ""
    country: str = ""
    """Two-letter ISO code."""
    enrichment: AccountEnrichment = AccountEnrichment()
    duplicate_of: str = ""
    """Customer account that AWS already knows for this customer (``ACTION_REQUIRED``)."""

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "CustomerAccount":
        account = payload.get("CustomerAccount") or payload.get("Account") or {}
        address = account.get("Address") or {}
        return cls(
            ref=partner_central("account", _text(payload, "Id")),
            version=_text(payload, "LastModifiedDate") or _text(payload, "CreatedDate"),
            status=_text(payload, "EnrichmentStatus") or _text(payload, "Status"),
            partner_id=_text(payload, "PartnerAccountIdentifier"),
            company=_text(account, "CompanyName"),
            website=_text(account, "WebsiteUrl"),
            domain=_text(account, "Domain"),
            country=_text(address, "CountryCode").upper(),
            enrichment=AccountEnrichment.from_payload(payload.get("AwsEnrichment")),
            duplicate_of=_last_segment(_text(payload, "ExistingCustomerAccountArn")),
        )

    @property
    def status_label(self) -> str:
        return STATUS_LABELS.get(self.status, self.status.lower())

    @property
    def enriched(self) -> bool:
        return self.status == EnrichmentStatus.ENRICHED

    @property
    def promising(self) -> bool:
        return self.enriched and self.enrichment.promising

    @property
    def facts(self) -> CompanyFacts:
        website = self.website or self.domain
        return CompanyFacts(self.company, website, country=self.country)

    def boond_company(self, prefix: str = DEFAULT_PREFIX) -> Ref | None:
        """Boond company named by the partner identifier, if it follows ``prefix``."""
        return company_of(self.partner_id, prefix)

    def lines(self) -> list[str]:
        """The account for the salesperson: AWS status, then what AWS knows."""
        status = f"Statut AWS : {self.status_label}"
        if self.duplicate_of:
            status += f" ({self.duplicate_of}), à fusionner dans Partner Central"
        return [
            f"Compte client Partner Central {self.ref.id}",
            status,
            *(self.enrichment.lines() if self.enriched else []),
        ]

    def tracked(self) -> dict[str, Any]:
        """Values whose change is told to the salesperson: AWS codes and scores only."""
        found = self.enrichment
        return {
            "status": self.status_label,
            "planning": found.planning_label,
            "solution": found.solution_score,
            "marketplace": found.marketplace_score,
            "programs": sorted(found.programs),
            "category": found.solution_category,
            "segment": found.segment,
        }


def partner_account_id(company: Ref, prefix: str = DEFAULT_PREFIX) -> str:
    """Partner identifier of the customer account of a Boond company."""
    if company.kind != "company":
        raise ValueError(f"une société Boond est attendue : {company.key}")
    return f"{prefix}{company.id}"


def company_of(partner_id: str, prefix: str = DEFAULT_PREFIX) -> Ref | None:
    """Boond company named by ``partner_id`` (``BOOND-CSOC123``), whatever its case."""
    if not prefix or not partner_id.upper().startswith(prefix.upper()):
        return None
    ident = partner_id[len(prefix) :]
    return boond("company", ident) if ident.isdigit() else None
