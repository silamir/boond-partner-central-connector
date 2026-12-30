"""ACE opportunity draft built from a Boond opportunity.

The draft combines two sources. **Boond** is the source of truth for the customer and the
project: company (name, website, city, postal code, country), main contact, and the title,
description and target close date of the opportunity. Missing or invalid data is fixed in
Boond, not in the draft.

**Claude** provides what Boond does not know: industry, use case, delivery models, sales
activities, needs from AWS, opportunity type and the customer's estimated monthly AWS spend
(``AceChoices``). These choices come from closed ACE lists, plus a number: the table keeps
them, with no free text, to rebuild the same draft at write time.

``AceDraft.problems`` checks what ACE requires to create the opportunity;
``AceDraft.payload`` is the ``CreateOpportunity`` request (without ``ClientToken``) that the
AWS Partner Central agent will write after the double validation. The salesperson sees this
draft, field by field, in the Boond action of the first validation.
"""

import html
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any, Final

import botocore.session

from boond_partner_central.boond_records import attribute, read_record, related
from boond_partner_central.fields import field_lines
from boond_partner_central.mappings import Ref, boond
from boond_partner_central.prices import price_problems
from boond_partner_central.review_queue import ToolCaller

CURRENCY: Final = "USD"
"""A spend in euros requires the AWS European Sovereign Cloud partition (aws-eusc)."""
DEFAULT_SOLUTION: Final = "Prestations du partenaire sur AWS"
"""Without a solution registered in Partner Central, ACE requires this description.

Each partner gives its own (``Settings.solution``)."""
STAGE: Final = "Prospect"
MAX_MONTHLY_SPEND: Final = 10_000_000

_SELLING = botocore.session.get_session().get_service_model("partnercentral-selling")
_CREATE = _SELLING.operation_model("CreateOpportunity").input_shape


def _enum(*path: str) -> frozenset[str]:
    shape: Any = _CREATE
    for name in path:
        shape = shape.members[name]
        if shape.type_name == "list":
            shape = shape.member
    return frozenset(shape.enum)


INDUSTRIES: Final = _enum("Customer", "Account", "Industry")
COUNTRY_CODES: Final = _enum("Customer", "Account", "Address", "CountryCode")
DELIVERY_MODELS: Final = _enum("Project", "DeliveryModels")
SALES_ACTIVITIES: Final = _enum("Project", "SalesActivities")
PRIMARY_NEEDS: Final = _enum("PrimaryNeedsFromAws")
OPPORTUNITY_TYPES: Final = _enum("OpportunityType")
USE_CASES: Final = frozenset(
    {
        "AI Machine Learning and Analytics",
        "Archiving",
        "Big Data: Data Warehouse/Data Integration/ETL/Data Lake/BI",
        "Blockchain",
        "Business Applications: Mainframe Modernization",
        "Business Applications & Contact Center",
        "Business Applications & SAP Production",
        "Centralized Operations Management",
        "Cloud Management Tools",
        "Cloud Management Tools & DevOps with Continuous Integration & Continuous Delivery (CICD)",
        "Configuration, Compliance & Auditing",
        "Connected Services",
        "Containers & Serverless",
        "Content Delivery & Edge Services",
        "Database",
        "Edge Computing/End User Computing",
        "Energy",
        "Enterprise Governance & Controls",
        "Enterprise Resource Planning",
        "Financial Services",
        "Healthcare and Life Sciences",
        "High Performance Computing",
        "Hybrid Application Platform",
        "Industrial Software",
        "IOT",
        "Manufacturing, Supply Chain and Operations",
        "Media & High performance computing (HPC)",
        "Migration/Database Migration",
        "Monitoring, logging and performance",
        "Monitoring & Observability",
        "Networking",
        "Outpost",
        "SAP",
        "Security & Compliance",
        "Storage & Backup",
        "Training",
        "VMC",
        "VMWare",
        "Web development & DevOps",
    }
)
"""Values of ``Project.CustomerUseCase`` (Selling API reference, Project type)."""

COUNTRIES: Final = {
    "france": "FR",
    "belgique": "BE",
    "suisse": "CH",
    "luxembourg": "LU",
    "monaco": "MC",
    "allemagne": "DE",
    "espagne": "ES",
    "italie": "IT",
    "portugal": "PT",
    "pays-bas": "NL",
    "irlande": "IE",
    "royaume-uni": "GB",
    "maroc": "MA",
    "tunisie": "TN",
    "algérie": "DZ",
    "canada": "CA",
    "états-unis": "US",
    "etats-unis": "US",
}
"""Countries as Boond writes them; a two-letter ISO code is accepted too."""

EMAIL: Final = re.compile(r"[a-z0-9!#$%&'*+/=?^_`{|}~.-]+@[a-z0-9.-]+\.[a-z]{2,}")
_TAG = re.compile(r"<[^>]+>")


@dataclass(frozen=True)
class AceChoices:
    """What Claude chooses for ACE: values from closed lists and an amount."""

    industry: str
    use_case: str
    monthly_aws_spend: int
    """Estimated monthly AWS spend of the customer, in US dollars."""
    delivery_models: tuple[str, ...] = ("Professional Services",)
    sales_activities: tuple[str, ...] = ("Initialized discussions with customer",)
    primary_needs: tuple[str, ...] = ("Co-Sell - Technical Consultation",)
    opportunity_type: str = "Net New Business"

    def problems(self) -> list[str]:
        found = [
            *_unknown("secteur", [self.industry], INDUSTRIES),
            *_unknown("cas d'usage", [self.use_case], USE_CASES),
            *_unknown("modèle de livraison", self.delivery_models, DELIVERY_MODELS),
            *_unknown("activité commerciale", self.sales_activities, SALES_ACTIVITIES),
            *_unknown("besoin d'AWS", self.primary_needs, PRIMARY_NEEDS),
            *_unknown("type d'opportunité", [self.opportunity_type], OPPORTUNITY_TYPES),
        ]
        for name, values in (
            ("modèle de livraison", self.delivery_models),
            ("activité commerciale", self.sales_activities),
            ("besoin d'AWS", self.primary_needs),
        ):
            if not values:
                found.append(f"{name} : au moins une valeur")
        if not 0 < self.monthly_aws_spend <= MAX_MONTHLY_SPEND:
            found.append(f"dépense AWS mensuelle hors bornes : {self.monthly_aws_spend}")
        return found

    def as_item(self) -> dict[str, Any]:
        """Value kept in the table: closed-list codes and amount."""
        return {
            "industry": self.industry,
            "use_case": self.use_case,
            "monthly_aws_spend": self.monthly_aws_spend,
            "delivery_models": list(self.delivery_models),
            "sales_activities": list(self.sales_activities),
            "primary_needs": list(self.primary_needs),
            "opportunity_type": self.opportunity_type,
        }

    @classmethod
    def from_item(cls, item: Mapping[str, Any]) -> "AceChoices":
        return cls(
            industry=str(item["industry"]),
            use_case=str(item["use_case"]),
            monthly_aws_spend=int(item["monthly_aws_spend"]),
            delivery_models=tuple(item["delivery_models"]),
            sales_activities=tuple(item["sales_activities"]),
            primary_needs=tuple(item["primary_needs"]),
            opportunity_type=str(item["opportunity_type"]),
        )


def _unknown(name: str, values: Iterable[str], allowed: frozenset[str]) -> list[str]:
    return [f"{name} inconnu d'ACE : {value!r}" for value in values if value not in allowed]


@dataclass(frozen=True)
class Customer:
    name: str
    website: str
    city: str
    postal_code: str
    country: str


@dataclass(frozen=True)
class Contact:
    first_name: str
    last_name: str
    email: str
    title: str


@dataclass(frozen=True)
class BoondFacts:
    """What the draft takes from Boond."""

    opportunity: Ref
    title: str
    description: str
    closing_date: str
    customer: Customer | None = None
    contact: Contact | None = None
    state: int | None = None
    """Boond state of the opportunity."""
    created: str = ""
    """Creation date of the opportunity in Boond (ISO 8601)."""


def plain_text(value: str) -> str:
    """Text of a Boond field, without HTML tags or extra whitespace."""
    return " ".join(html.unescape(_TAG.sub(" ", value)).split())


async def read_facts(client: ToolCaller, opportunity: Ref) -> BoondFacts:
    """The Boond opportunity, its company and its main contact, through the Gateway."""
    data = await read_record(client, "boond_opportunities_information", opportunity.id)
    customer = contact = None
    company_id = related(data, "company")
    if company_id:
        company = await read_record(client, "boond_companies_information", company_id)
        customer = Customer(
            name=attribute(company, "name"),
            website=attribute(company, "website"),
            city=attribute(company, "town"),
            postal_code=attribute(company, "postcode"),
            country=attribute(company, "country"),
        )
    contact_id = related(data, "contact")
    if contact_id:
        person = await read_record(client, "boond_contacts_information", contact_id)
        contact = Contact(
            first_name=attribute(person, "firstName"),
            last_name=attribute(person, "lastName"),
            email=attribute(person, "email1").lower(),
            title=attribute(person, "function"),
        )
    state = attribute(data, "state")
    return BoondFacts(
        opportunity=opportunity,
        title=attribute(data, "title"),
        description=plain_text(attribute(data, "description")),
        closing_date=attribute(data, "closingDate")[:10],
        customer=customer,
        contact=contact,
        state=int(state) if state.isdecimal() else None,
        created=attribute(data, "creationDate"),
    )


def country_code(country: str) -> str | None:
    """Two-letter ISO code of a Boond country, if it is known."""
    value = country.strip()
    if value.upper() in COUNTRY_CODES and len(value) == 2:
        return value.upper()
    return COUNTRIES.get(value.lower())


def website_url(website: str) -> str:
    value = website.strip()
    if value and not re.match(r"https?://", value, re.IGNORECASE):
        return f"https://{value}"
    return value


@dataclass(frozen=True)
class AceDraft:
    """ACE opportunity to create, taken from Boond and from Claude's choices."""

    facts: BoondFacts
    choices: AceChoices
    catalog: str
    solution: str = DEFAULT_SOLUTION
    """Partner solution (``Settings.solution``)."""

    @property
    def partner_identifier(self) -> str:
        """Prefixed Boond ID (``AO…``), to find the opportunity in ACE."""
        return partner_identifier(self.facts.opportunity)

    def problems(self, today: date) -> list[str]:
        """What prevents ACE from creating the opportunity; empty if the draft is complete."""
        facts, customer = self.facts, self.facts.customer
        found = list(self.choices.problems())
        if customer is None:
            found.append("aucune société sur l'opportunité Boond")
        else:
            found.extend(_customer_problems(customer))
        if not facts.title:
            found.append("titre de l'opportunité Boond manquant")
        elif len(facts.title) > 255:
            found.append("titre de l'opportunité Boond trop long (255 caractères au plus)")
        if len(facts.description) < 20:
            found.append(
                "description de l'opportunité Boond trop courte (20 caractères au moins) : "
                "le problème métier du client est obligatoire dans ACE"
            )
        found.extend(price_problems(facts.title, facts.description))
        found.extend(_closing_problems(facts.closing_date, today))
        return found

    def payload(self) -> dict[str, Any]:
        """``CreateOpportunity`` request, without ``ClientToken`` (see ``problems``)."""
        facts, choices = self.facts, self.choices
        customer = facts.customer or Customer("", "", "", "", "")
        address = {"CountryCode": country_code(customer.country) or customer.country}
        if customer.city:
            address["City"] = customer.city
        if customer.postal_code:
            address["PostalCode"] = customer.postal_code
        account = {
            "CompanyName": customer.name,
            "Industry": choices.industry,
            "WebsiteUrl": website_url(customer.website),
            "Address": address,
        }
        request: dict[str, Any] = {
            "Catalog": self.catalog,
            "PartnerOpportunityIdentifier": self.partner_identifier,
            "OpportunityType": choices.opportunity_type,
            "NationalSecurity": "No",
            "PrimaryNeedsFromAws": list(choices.primary_needs),
            "Marketing": {"Source": "None"},
            "Customer": {"Account": account},
            "Project": {
                "Title": facts.title,
                "CustomerBusinessProblem": facts.description[:2000],
                "CustomerUseCase": choices.use_case,
                "OtherSolutionDescription": self.solution,
                "DeliveryModels": list(choices.delivery_models),
                "ExpectedCustomerSpend": [
                    {
                        "Amount": str(choices.monthly_aws_spend),
                        "CurrencyCode": CURRENCY,
                        "Frequency": "Monthly",
                        "TargetCompany": "AWS",
                    }
                ],
                "SalesActivities": list(choices.sales_activities),
            },
            "LifeCycle": {"Stage": STAGE, "TargetCloseDate": facts.closing_date},
        }
        contact = facts.contact
        if contact and contact.last_name and EMAIL.fullmatch(contact.email):
            request["Customer"]["Contacts"] = [
                {
                    key: value
                    for key, value in (
                        ("Email", contact.email),
                        ("FirstName", contact.first_name),
                        ("LastName", contact.last_name),
                        ("BusinessTitle", contact.title[:80]),
                    )
                    if value
                }
            ]
        return request

    def lines(self) -> list[str]:
        """The draft field by field, for the Boond action of the first validation."""
        request = {key: value for key, value in self.payload().items() if key != "Catalog"}
        return [f"Brouillon ACE (catalog {self.catalog}) :", *field_lines(request)]


def _customer_problems(customer: Customer) -> list[str]:
    found = []
    if not customer.name:
        found.append("nom de la société Boond manquant")
    elif len(customer.name) > 120:
        found.append("nom de la société Boond trop long (120 caractères au plus)")
    if len(customer.website.strip()) < 4:
        found.append("site web de la société manquant dans Boond")
    if not customer.country:
        found.append("pays de la société manquant dans Boond")
    elif country_code(customer.country) is None:
        found.append(f"pays de la société inconnu : {customer.country!r}")
    return found


def _closing_problems(closing_date: str, today: date) -> list[str]:
    if not closing_date:
        return ["date de clôture visée manquante dans Boond"]
    try:
        closing = date.fromisoformat(closing_date)
    except ValueError:
        return [f"date de clôture visée illisible : {closing_date!r}"]
    if closing < today:
        return [f"date de clôture visée passée ({closing_date}) : à mettre à jour dans Boond"]
    return []


def partner_identifier(opportunity: Ref) -> str:
    """ACE partner ID of a Boond opportunity: ``AO`` followed by its ID."""
    return f"AO{opportunity.id}"


def opportunity_ref(identifier: str) -> Ref:
    """Boond opportunity of an ``AO…`` prefixed ID from ACE."""
    if not re.fullmatch(r"AO\d+", identifier):
        raise ValueError(f"identifiant partenaire inattendu : {identifier!r}")
    return boond("opportunity", identifier.removeprefix("AO"))
