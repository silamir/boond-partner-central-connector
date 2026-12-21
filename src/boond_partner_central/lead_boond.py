"""Un lead Partner Central dans Boond, sans doublon (LEAD-03).

**Proposition.** ``plan_lines`` dit au commercial ce qui sera écrit : la
société Boond retenue (rapprochement sûr ou à confirmer, avec son score et
ses raisons) ou la société à créer, le contact à reprendre ou à créer, et la
note qui portera l'enrichissement AWS et la motion recommandée.

**Écriture.** Après la validation dans Boond, ``write_validated_leads`` écrit
chaque lead validé : la société retenue, sinon une société Boond trouvée
depuis avec un rapprochement sûr, sinon une nouvelle société ; puis le contact
du lead, repris s'il existe déjà dans la société ; puis une note sur le
contact. Le lien lead ↔ société est enregistré dans la table avec l'état
``written``, dans la même transaction.

**Sans doublon.** Un lead lié n'est plus proposé (``boond_partner_central.leads``). Un seul
run écrit un lead à la fois (``MappingStore.claim``). Une société créée est
notée dans la table aussitôt (``remember_created``) : si l'écriture s'arrête
avant la fin, le run suivant la reprend au lieu d'en créer une autre, et
retrouve le contact par son e-mail ou son nom.
"""

import asyncio
from dataclasses import dataclass, field
from typing import Any, Final

from botocore.exceptions import BotoCoreError, ClientError
from mcp.shared.exceptions import MCPError

from boond_partner_central.boond_companies import (
    COUNTRY_NAMES,
    create,
    find_companies,
    find_contact,
)
from boond_partner_central.boond_records import BoondReadError
from boond_partner_central.leads import Lead
from boond_partner_central.mappings import (
    Action,
    MappingStore,
    Proposal,
    Ref,
    State,
    TransitionRefused,
)
from boond_partner_central.matching import Candidate
from boond_partner_central.partner_central_reader import PartnerCentralReader
from boond_partner_central.review_queue import Anchor, BoondReviewQueue, ReviewError

NOT_FOUND: Final = "ResourceNotFoundException"
MAX_PROBLEM: Final = 500
"""Caractères du besoin du client repris dans les textes Boond."""


def _score_text(candidate: Candidate[Ref]) -> str:
    found = candidate.score
    return f"score {found.value:.2f} : {', '.join(found.reasons)}"


def plan_lines(lead: Lead, company: Candidate[Ref] | None) -> list[str]:
    """Ce que l'agent écrira dans Boond si le commercial valide."""
    if company is None:
        where = ", ".join(v for v in (lead.website, lead.city, lead.country) if v)
        society = f"- Société : créer « {lead.company} »" + (f" ({where})" if where else "")
        society += " ; aucune société Boond proche."
    elif company.score.certain:
        society = (
            f"- Société : rattacher le lead à la société Boond {company.key.id} "
            f"« {company.facts.name} » (rapprochement sûr, {_score_text(company)})."
        )
    else:
        society = (
            f"- Société : rattacher le lead à la société Boond {company.key.id} "
            f"« {company.facts.name} » (RAPPROCHEMENT À CONFIRMER, {_score_text(company)}). "
            "Valide seulement si c'est bien la même société ; sinon, refuse."
        )
    contact = lead.contact
    if contact and contact.first_name and contact.last_name:
        who = f"{contact.first_name} {contact.last_name}"
        details = ", ".join(v for v in (contact.title, contact.email) if v)
        person = f"- Contact : reprendre {who} s'il existe déjà dans la société, sinon le créer"
        person += f" ({details})." if details else "."
    else:
        person = (
            "- Contact : aucun nom complet dans le lead ; la note ira sur la fiche du validateur."
        )
    return [
        "À écrire dans Boond après validation :",
        society,
        person,
        "- Note : l'enrichissement AWS et la motion recommandée ci-dessous.",
    ]


def company_arguments(lead: Lead) -> dict[str, Any]:
    return {
        "name": lead.company,
        "website": lead.website,
        "city": lead.city,
        "country": COUNTRY_NAMES.get(lead.country, ""),
        "note": (
            f"Créée par Boond Co-sell Copilot depuis le lead Partner Central {lead.ref.id}, "
            "après validation dans Boond."
        ),
    }


def contact_arguments(lead: Lead, company: Ref) -> dict[str, Any] | None:
    contact = lead.contact
    if contact is None or not (contact.first_name and contact.last_name):
        return None
    return {
        "firstName": contact.first_name,
        "lastName": contact.last_name,
        "email1": contact.email,
        "phone1": contact.phone,
        "title": contact.title,
        "companyId": company.id,
        "city": lead.city,
        "country": COUNTRY_NAMES.get(lead.country, ""),
    }


def note_lines(lead: Lead, company: Ref) -> list[str]:
    """La note posée dans Boond une fois le lead écrit."""
    lines = [
        f"Co-sell AWS · lead Partner Central {lead.ref.id}",
        f"Lead AWS rattaché à la société Boond {company.id} après validation.",
    ]
    for line in lead.lines():
        lines.append(line if len(line) <= MAX_PROBLEM else line[: MAX_PROBLEM - 1] + "…")
    return lines


@dataclass
class LeadWrites:
    written: list[str] = field(default_factory=list)
    """Leads écrits dans Boond et liés à leur société."""
    failed: list[str] = field(default_factory=list)
    """Lead introuvable dans Partner Central : la proposition passe en erreur."""
    retry: list[str] = field(default_factory=list)
    """Écriture interrompue : la proposition reste validée, pour le run suivant."""
    busy: list[str] = field(default_factory=list)
    """Un autre run écrit déjà ce lead."""


@dataclass(frozen=True)
class _LeadWriter:
    store: MappingStore
    queue: BoondReviewQueue
    reader: PartnerCentralReader
    validator: Ref | None
    done: LeadWrites

    async def handle(self, proposal: Proposal) -> None:
        subject, version = proposal.subject, proposal.version
        described = subject.describe(version)
        if not await asyncio.to_thread(self.store.claim, subject, version):
            self.done.busy.append(described)
            return
        try:
            engagement = await asyncio.to_thread(self.reader.get_lead, subject.source.id)
        except ClientError as error:
            if error.response["Error"]["Code"] != NOT_FOUND:
                raise
            await asyncio.to_thread(self.store.mark_error, subject, version, "lead_not_found")
            self.done.failed.append(described)
            return
        lead = Lead.from_engagement(engagement)
        company = await self._company(proposal, lead)
        contact = await self._contact(lead, company)
        if contact is not None:
            anchor = Anchor(contact, company)
        elif self.validator is not None:
            anchor = Anchor(self.validator)
        else:
            raise ReviewError("aucune ressource Boond n'est désignée pour valider ce stage")
        await self.queue.post_report(anchor, note_lines(lead, company))
        await asyncio.to_thread(self.store.mark_written, subject, version, company)
        self.done.written.append(described)

    async def _company(self, proposal: Proposal, lead: Lead) -> Ref:
        known = proposal.target or proposal.created
        if known is not None:
            return known
        client = self.queue.client
        found = await find_companies(client, lead.facts)
        if found and found[0].score.certain:
            return found[0].key
        company = await create(client, "boond_companies_create", "company", company_arguments(lead))
        await asyncio.to_thread(
            self.store.remember_created, proposal.subject, proposal.version, company
        )
        return company

    async def _contact(self, lead: Lead, company: Ref) -> Ref | None:
        arguments = contact_arguments(lead, company)
        if arguments is None or lead.contact is None:
            return None
        client = self.queue.client
        existing = await find_contact(client, company, lead.contact.person)
        return existing or await create(client, "boond_contacts_create", "contact", arguments)


async def write_validated_leads(
    store: MappingStore,
    queue: BoondReviewQueue,
    reader: PartnerCentralReader,
    validator: Ref | None,
) -> LeadWrites:
    """Écrit dans Boond chaque lead validé par un commercial."""
    validated = await asyncio.to_thread(lambda: list(store.in_state(State.VALIDATED)))
    writer = _LeadWriter(store, queue, reader, validator, LeadWrites())
    for proposal in validated:
        if proposal.subject.action is not Action.LEAD_TO_BOOND:
            continue
        try:
            await writer.handle(proposal)
        except TransitionRefused:
            continue  # la proposition a changé depuis la lecture : elle attendra le run suivant
        except (ClientError, BotoCoreError, BoondReadError, ReviewError, MCPError):
            # La réservation expire : le run suivant reprend là où celui-ci s'est arrêté.
            writer.done.retry.append(proposal.subject.describe(proposal.version))
    return writer.done
