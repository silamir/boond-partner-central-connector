"""Sociétés et contacts Boond : candidats au rapprochement, puis création.

``find_companies`` cherche dans Boond les sociétés qui pourraient être celle
d'un lead (LEAD-02) : par le domaine de son site et de ses e-mails (sociétés
et contacts), puis par son nom. Les fiches trouvées sont lues en détail et
classées par ``boond_partner_central.matching``. ``find_contact`` retrouve une personne dans
une société, par son e-mail ou son nom. ``create_company`` et
``create_contact`` écrivent dans Boond (LEAD-03), après la validation du
commercial seulement.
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
"""Fiches lues en détail par recherche : la Gateway compte chaque appel."""
LEGAL_ID_ATTRIBUTES: Final = ("siret", "siren", "registrationNumber", "vatNumber")
"""Attributs Boond qui peuvent porter l'identifiant légal d'une société."""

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
"""Pays tels que Boond les écrit, par code ISO."""

_CREATED_ID: Final = re.compile(r"\bID: (\d+)")


def facts_of(data: Mapping[str, Any]) -> CompanyFacts:
    """Ce qui identifie une société Boond, d'après sa fiche « information »."""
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
    """Sociétés des contacts trouvés, avec les e-mails de ces contacts (indice de domaine)."""
    found: dict[str, tuple[str, ...]] = {}
    for contact_id in contact_ids:
        data = await read_record(client, "boond_contacts_information", contact_id)
        company, email = related(data, "company"), attribute(data, "email1")
        if company:
            found[company] = found.get(company, ()) + ((email,) if email else ())
    return found


async def candidate_ids(client: ToolCaller, facts: CompanyFacts) -> dict[str, tuple[str, ...]]:
    """Sociétés Boond à comparer, même domaine d'abord puis nom proche.

    Pour chacune, les e-mails des contacts qui l'ont fait trouver : ils
    comptent comme les e-mails de la société.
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
    """Sociétés Boond qui pourraient être ``facts``, de la plus sûre à la moins sûre."""
    others = []
    for ident, emails in list((await candidate_ids(client, facts)).items())[: MAX_DETAILS * 2]:
        ref = boond("company", ident)
        known = await company_facts(client, ref)
        others.append((ref, replace(known, emails=known.emails + emails)))
    return ranked(facts, others)


async def find_contact(client: ToolCaller, company: Ref, person: Person) -> Ref | None:
    """Contact de ``company`` qui est ``person`` : même e-mail, ou même nom sans e-mail."""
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
    """Crée une fiche Boond ; les champs vides ne sont pas envoyés."""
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
