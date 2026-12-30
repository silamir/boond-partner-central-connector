"""Partner Central prospect built from a Boond opportunity that is still a lead.

A prospect is an engagement with a ``Lead`` context, in the "Leads" section of Partner Central.
It is not an ACE opportunity. ``ProspectPayload`` holds exactly what is sent: the company (name,
website, address), the contact (name, e-mail, job title), the title of the Boond opportunity as
the need, and where it comes from. The description of the opportunity and the phone number of the
contact are never sent: no human reads the prospect before it is created.

**Its origin** is ``AO<id>``, in ``SourceId``: it finds a prospect created by an interrupted run,
and tells a prospect that comes from Boond from one that AWS or an import created.

Partner Central checks neither the e-mail nor the job title (a prospect with an invalid address
is created) and cannot delete a prospect: ``prospect_problems`` checks them first.
"""

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import astuple, dataclass
from typing import Any, Final

from boond_partner_central.ace_draft import (
    EMAIL,
    BoondFacts,
    Contact,
    country_code,
    partner_identifier,
    website_url,
)
from boond_partner_central.fields import field_lines
from boond_partner_central.mappings import Ref, boond
from boond_partner_central.matching import CompanyFacts
from boond_partner_central.prices import mentions_price

SOURCE_NAME: Final = "BoondManager"
SOURCE_TYPE: Final = "Partner"
MAX_NAME: Final = 120
MAX_PERSON: Final = 80
MAX_TEXT: Final = 255
_SOURCE: Final = re.compile(r"AO(\d+)")


def boond_source(source_id: str) -> Ref | None:
    """Boond opportunity that ``SourceId`` names, if the prospect comes from Boond."""
    found = _SOURCE.fullmatch(source_id)
    return boond("opportunity", found.group(1)) if found else None


def prospect_problems(facts: BoondFacts) -> list[str]:
    """What is missing in Boond to create the prospect; empty if everything is there."""
    found = []
    if facts.customer is None or not facts.customer.name:
        found.append("société, avec son nom")
    elif len(facts.customer.name) > MAX_NAME:
        found.append(f"nom de la société de {MAX_NAME} caractères au plus")
    if not facts.title:
        found.append("titre de l'opportunité")
    elif mentions_price(facts.title):
        found.append("titre de l'opportunité sans prix (TJM, tarif, marge)")
    return [*found, *_contact_problems(facts.contact)]


def _contact_problems(contact: Contact | None) -> list[str]:
    if contact is None:
        return ["contact de l'opportunité"]
    found = [
        label
        for value, label in (
            (contact.first_name, "prénom du contact"),
            (contact.last_name, "nom du contact"),
            (contact.title, "fonction du contact"),
        )
        if not value
    ]
    if max(len(contact.first_name), len(contact.last_name)) > MAX_PERSON:
        found.append(f"nom et prénom du contact de {MAX_PERSON} caractères au plus")
    if not EMAIL.fullmatch(contact.email):
        found.append("adresse e-mail valide du contact")
    return found


@dataclass(frozen=True)
class ProspectPayload:
    """Prospect to create for a Boond opportunity: exactly what is sent."""

    opportunity: Ref
    company: str
    website: str
    country: str
    city: str
    postal_code: str
    first_name: str
    last_name: str
    email: str
    job_title: str
    need: str
    since: str
    """Creation date of the Boond opportunity."""

    @classmethod
    def of(cls, facts: BoondFacts) -> "ProspectPayload | None":
        """What to send; ``None`` while something is missing (``prospect_problems``)."""
        customer, contact = facts.customer, facts.contact
        if prospect_problems(facts) or customer is None or contact is None:
            return None
        website = website_url(customer.website)
        return cls(
            opportunity=facts.opportunity,
            company=customer.name,
            website=website if len(website) <= MAX_TEXT else "",
            country=country_code(customer.country) or "",
            city=customer.city[:MAX_TEXT],
            postal_code=customer.postal_code[:20],
            first_name=contact.first_name,
            last_name=contact.last_name,
            email=contact.email,
            job_title=contact.title[:MAX_TEXT],
            need=facts.title[:MAX_TEXT],
            since=facts.created[:10],
        )

    @property
    def partner_id(self) -> str:
        return partner_identifier(self.opportunity)

    @property
    def version(self) -> str:
        """Fingerprint of the fields sent: the table keeps it, never the fields."""
        fields = [self.opportunity.key, *astuple(self)[1:]]
        return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()[:16]

    @property
    def client_token(self) -> str:
        """Same opportunity, same fields: Partner Central creates the prospect only once."""
        return f"{self.partner_id}-{self.version}"

    @property
    def facts(self) -> CompanyFacts:
        return CompanyFacts(self.company, self.website, (self.email,), country=self.country)

    def lead(self) -> dict[str, Any]:
        """``Lead`` context of the engagement."""
        address = _filled(
            {"CountryCode": self.country, "City": self.city, "PostalCode": self.postal_code}
        )
        interaction = _filled(
            {
                "SourceType": SOURCE_TYPE,
                "SourceId": self.partner_id,
                "SourceName": SOURCE_NAME,
                "InteractionDate": f"{self.since}T00:00:00+00:00" if self.since else "",
                "BusinessProblem": self.need,
            }
        )
        interaction["Contact"] = {
            "FirstName": self.first_name,
            "LastName": self.last_name,
            "Email": self.email,
            "BusinessTitle": self.job_title,
        }
        customer = _filled(
            {"CompanyName": self.company, "WebsiteUrl": self.website, "Address": address}
        )
        return {"Customer": customer, "Interactions": [interaction]}

    def request(self, catalog: str) -> dict[str, Any]:
        """Arguments of ``CreateEngagement``, idempotency token included."""
        return {
            "Catalog": catalog,
            "ClientToken": self.client_token,
            "Title": f"Boond {self.partner_id}"[:40],
            "Contexts": [{"Type": "Lead", "Payload": {"Lead": self.lead()}}],
        }

    def lines(self) -> list[str]:
        """What was sent, field by field, for the Boond note."""
        return field_lines(self.lead())


def _filled(values: Mapping[str, Any]) -> dict[str, Any]:
    return {name: value for name, value in values.items() if value}
