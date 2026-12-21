"""Boond companies and contacts: match candidates, then creation.

``find_companies`` searches Boond for the companies that could be a lead's company: by the
domain of its website and e-mails (companies and contacts), then by its name. The records
found are read in detail and ranked by ``boond_partner_central.matching``. ``find_contact``
finds a person in a company, by e-mail or name. ``create_company`` and ``create_contact``
write to Boond, only after the salesperson's validation.
"""

import re
from collections.abc import Mapping
from dataclasses import replace
from typing import Any, Final

from boond_partner_central.ace_draft import country_code
from boond_partner_central.agent.boond_gateway import TOOL_PREFIX
from boond_partner_central.boond_records import (
    BoondWriteError,
    attribute,
    call,
    read_record,
    related,
    search_ids,
    text_of,
)
from boond_partner_central.mappings import Ref, boond
from boond_partner_central.matching import (
    Candidate,
    CompanyFacts,
    Person,
    normalize_name,
    ranked,
    same_person,
)
from boond_partner_central.review_queue import ToolCaller

SEARCH_SIZE: Final = 10
MAX_DETAILS: Final = 5
"""Records read in detail per search: the Gateway counts every call."""
LEGAL_ID_ATTRIBUTES: Final = ("siret", "siren", "registrationNumber", "vatNumber")
"""Boond attributes that can hold a company's legal identifier."""

COUNTRY_NAMES: Final = {
    "FR": "France",
    "BE": "Belgique",
    "CH": "Suisse",
    "LU": "Luxembourg",
    "MC": "Monaco",
    "DE": "Allemagne",
    "ES": "Espagne",
    "IT": "Italie",
    "PT": "Portugal",
    "NL": "Pays-Bas",
    "IE": "Irlande",
    "GB": "Royaume-Uni",
    "MA": "Maroc",
    "TN": "Tunisie",
    "DZ": "Algérie",
    "CA": "Canada",
    "US": "États-Unis",
}
"""Country names as Boond writes them, by ISO code."""

_CREATED_ID: Final = re.compile(r"\bID: (\d+)")


def facts_of(data: Mapping[str, Any]) -> CompanyFacts:
    """Return what identifies a Boond company, from its "information" record."""
    legal = next(
        (attribute(data, name) for name in LEGAL_ID_ATTRIBUTES if attribute(data, name)), ""
    )
    email = attribute(data, "email1")
    return CompanyFacts(
        name=attribute(data, "name"),
        website=attribute(data, "website"),
        emails=(email,) if email else (),
        legal_id=legal,
        country=country_code(attribute(data, "country")) or "",
    )


async def company_facts(client: ToolCaller, company: Ref) -> CompanyFacts:
    return facts_of(await read_record(client, "boond_companies_information", company.id))


async def _search(client: ToolCaller, tool: str, kind: str, arguments: dict[str, Any]) -> list[str]:
    text = await call(client, tool, {**arguments, "pageSize": SEARCH_SIZE})
    return search_ids(text, kind)[:MAX_DETAILS]


async def _companies_of_contacts(
    client: ToolCaller, contact_ids: list[str]
) -> dict[str, tuple[str, ...]]:
    """Return the companies of the contacts found, with those contacts' e-mails (domain hint)."""
    found: dict[str, tuple[str, ...]] = {}
    for contact_id in contact_ids:
        data = await read_record(client, "boond_contacts_information", contact_id)
        company, email = related(data, "company"), attribute(data, "email1")
        if company:
            found[company] = found.get(company, ()) + ((email,) if email else ())
    return found


async def candidate_ids(client: ToolCaller, facts: CompanyFacts) -> dict[str, tuple[str, ...]]:
    """Return the Boond companies to compare: same domain first, then a close name.

    Each one comes with the e-mails of the contacts that led to it: they count as the
    company's e-mails.
    """
    found: dict[str, tuple[str, ...]] = {}
    for domain in sorted(facts.domains):
        query = {"keywords": domain, "keywordsType": "emails"}
        for ident in await _search(client, "boond_companies_search", "company", query):
            found.setdefault(ident, ())
        contacts = await _search(client, "boond_contacts_search", "contact", query)
        for ident, emails in (await _companies_of_contacts(client, contacts)).items():
            found[ident] = found.get(ident, ()) + emails
    name = normalize_name(facts.name)
    if name:
        query = {"keywords": name, "keywordsType": "name"}
        for ident in await _search(client, "boond_companies_search", "company", query):
            found.setdefault(ident, ())
    return found


async def find_companies(client: ToolCaller, facts: CompanyFacts) -> list[Candidate[Ref]]:
    """Return the Boond companies that could be ``facts``, from most to least certain."""
    others = []
    for ident, emails in list((await candidate_ids(client, facts)).items())[: MAX_DETAILS * 2]:
        ref = boond("company", ident)
        known = await company_facts(client, ref)
        others.append((ref, replace(known, emails=known.emails + emails)))
    return ranked(facts, others)


async def find_contact(client: ToolCaller, company: Ref, person: Person) -> Ref | None:
    """Return the ``company`` contact who is ``person``: same e-mail, or same name if no e-mail."""
    queries = []
    if person.email:
        queries.append({"keywords": person.email, "keywordsType": "emails"})
    if person.last_name and person.first_name:
        queries.append(
            {"keywords": f"{person.last_name}#{person.first_name}", "keywordsType": "fullName"}
        )
    for query in queries:
        for contact_id in await _search(client, "boond_contacts_search", "contact", query):
            data = await read_record(client, "boond_contacts_information", contact_id)
            known = Person(
                attribute(data, "firstName"), attribute(data, "lastName"), attribute(data, "email1")
            )
            if related(data, "company") == company.id and same_person(person, known):
                return boond("contact", contact_id)
    return None


async def create(client: ToolCaller, tool: str, kind: str, arguments: Mapping[str, Any]) -> Ref:
    """Create a Boond record; empty fields are not sent."""
    sent = {name: value for name, value in arguments.items() if value not in ("", None)}
    result = await client.call_tool(TOOL_PREFIX + tool, sent)
    text = text_of(result)
    if result.is_error:
        first = text.strip().splitlines()[:1] or ["sans message"]
        raise BoondWriteError(f"{tool} : {first[0][:300]}")
    ident = (result.structured_content or {}).get("id")
    if ident is None:
        found = _CREATED_ID.search(text)
        if found is None:
            raise BoondWriteError(f"{tool} : identifiant de la fiche créée introuvable")
        ident = found.group(1)
    return boond(kind, str(ident))
