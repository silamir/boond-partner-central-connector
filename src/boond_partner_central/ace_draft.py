"""Brouillon d'opportunité ACE à partir d'une opportunité Boond (ACE-02).

Le brouillon réunit deux sources. **Boond** est la source de vérité du client
et du projet : société (nom, site, ville, code postal, pays), contact
principal, titre, description et date de clôture visée de l'opportunité. Une
donnée absente ou invalide se corrige dans Boond, pas dans le brouillon.

**Claude** apporte ce que Boond ne sait pas : secteur, cas d'usage, modèles de
livraison, activités commerciales, besoins d'AWS, type d'opportunité et
dépense AWS mensuelle estimée du client (``AceChoices``). Ces choix viennent
de listes fermées d'ACE, plus un nombre : la table les garde, sans texte
libre, pour reconstruire le même brouillon au moment de l'écriture.

``AceDraft.problems`` vérifie ce qu'ACE exige pour créer l'opportunité ;
``AceDraft.payload`` est la requête ``CreateOpportunity`` (sans
``ClientToken``) que l'agent MCP Partner Central écrira après la double
validation (ACE-03). Le commercial voit ce brouillon, champ par champ, dans
l'action Boond de la validation n° 1.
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
from boond_partner_central.review_queue import ToolCaller

CURRENCY: Final = "USD"
"""Une dépense en euros exige la partition du cloud souverain européen (aws-eusc)."""
DEFAULT_SOLUTION: Final = "Prestations du partenaire sur AWS"
"""Sans solution enregistrée dans Partner Central, ACE exige cette description.

Chaque partenaire donne la sienne (``Settings.solution``)."""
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
"""Valeurs de ``Project.CustomerUseCase`` (référence de l'API Selling, type Project)."""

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
"""Pays tels que Boond les écrit ; un code ISO à deux lettres est aussi accepté."""

_EMAIL = re.compile(r"[a-z0-9!#$%&'*+/=?^_`{|}~.-]+@[a-z0-9.-]+\.[a-z]{2,}")
_TAG = re.compile(r"<[^>]+>")


@dataclass(frozen=True)
class AceChoices:
    """Ce que Claude choisit pour ACE : des valeurs de listes fermées et un montant."""

    industry: str
    use_case: str
    monthly_aws_spend: int
    """Dépense AWS mensuelle estimée du client, en dollars US."""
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
        """Valeur gardée dans la table : codes de listes fermées et montant."""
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
    """Ce que le brouillon prend dans Boond."""

    opportunity: Ref
    title: str
    description: str
    closing_date: str
    customer: Customer | None = None
    contact: Contact | None = None


def plain_text(value: str) -> str:
    """Texte d'un champ Boond, sans balises HTML ni espaces superflus."""
    return " ".join(html.unescape(_TAG.sub(" ", value)).split())


async def read_facts(client: ToolCaller, opportunity: Ref) -> BoondFacts:
    """L'opportunité Boond, sa société et son contact principal, par la Gateway."""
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
    return BoondFacts(
        opportunity=opportunity,
        title=attribute(data, "title"),
        description=plain_text(attribute(data, "description")),
        closing_date=attribute(data, "closingDate")[:10],
        customer=customer,
        contact=contact,
    )


def country_code(country: str) -> str | None:
    """Code ISO à deux lettres d'un pays Boond, s'il est connu."""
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
    """Opportunité ACE à créer, tirée de Boond et des choix de Claude."""

    facts: BoondFacts
    choices: AceChoices
    catalog: str
    solution: str = DEFAULT_SOLUTION
    """Solution du partenaire (``Settings.solution``)."""

    @property
    def partner_identifier(self) -> str:
        """Identifiant Boond préfixé (``AO…``), pour retrouver l'opportunité dans ACE."""
        return partner_identifier(self.facts.opportunity)

    def problems(self, today: date) -> list[str]:
        """Ce qui empêche ACE de créer l'opportunité ; vide si le brouillon est complet."""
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
        found.extend(_closing_problems(facts.closing_date, today))
        return found

    def payload(self) -> dict[str, Any]:
        """Requête ``CreateOpportunity``, sans ``ClientToken`` (voir ``problems``)."""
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
        if contact and contact.last_name and _EMAIL.fullmatch(contact.email):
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
        """Le brouillon champ par champ, pour l'action Boond de la validation n° 1."""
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
    """Identifiant partenaire ACE d'une opportunité Boond : ``AO`` et son identifiant."""
    return f"AO{opportunity.id}"


def opportunity_ref(identifier: str) -> Ref:
    """Opportunité Boond d'un identifiant préfixé ``AO…`` d'ACE."""
    if not re.fullmatch(r"AO\d+", identifier):
        raise ValueError(f"identifiant partenaire inattendu : {identifier!r}")
    return boond("opportunity", identifier.removeprefix("AO"))
