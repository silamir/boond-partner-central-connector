"""Claude's tools for Partner Central leads.

``lead_candidates`` reads the leads not yet handled, their AWS enrichment and
the Boond companies that could be theirs (read only). ``propose_lead``
proposes to write a lead in Boond: the code reads the lead again, picks the
company, and puts in Boond the exact text of what will be written; the
salesperson approves or rejects it (``boond_partner_central.review``), then
``boond_partner_central.lead_boond`` writes.
"""

import asyncio
from typing import Any, Final

from anthropic import beta_async_tool
from anthropic.lib.tools import BetaAsyncFunctionTool, ToolError
from botocore.exceptions import BotoCoreError, ClientError
from mcp.shared.exceptions import MCPError

from boond_partner_central.agent.tools import Proposals, as_json, bounded, parse_ref
from boond_partner_central.boond_companies import company_facts, find_companies
from boond_partner_central.boond_records import BoondReadError
from boond_partner_central.lead_boond import MAX_PROBLEM, plan_lines
from boond_partner_central.leads import MOTION_LABELS, Lead, unhandled_leads
from boond_partner_central.mappings import Action, MappingStore, Ref, Subject, System
from boond_partner_central.matching import Candidate, score
from boond_partner_central.partner_central_reader import PartnerCentralReader
from boond_partner_central.prospect_draft import boond_source
from boond_partner_central.review_queue import Draft, ToolCaller
from boond_partner_central.texts import DEFAULT_TEXTS

NEW_COMPANY: Final = "new"
MAX_MATCHES: Final = 3


def _match(candidate: Candidate[Ref]) -> dict[str, Any]:
    return {
        "company": candidate.key.key,
        "name": candidate.facts.name,
        "score": candidate.score.value,
        "certain": candidate.score.certain,
        "reasons": list(candidate.score.reasons),
    }


def _brief(lead: Lead) -> dict[str, Any]:
    contact = lead.contact
    return {
        "company": lead.company,
        "website": lead.website,
        "country": lead.country,
        "industry": lead.industry,
        "contact": f"{contact.first_name} {contact.last_name}, {contact.title}".strip(", ")
        if contact
        else None,
        "use_case": lead.use_case,
        "business_problem": lead.business_problem[:MAX_PROBLEM],
        "qualification": lead.qualification,
        "enrichment": lead.enrichment.lines(),
        "motion": MOTION_LABELS[lead.motion],
    }


async def _followed_by(store: MappingStore, lead: Ref) -> Ref | None:
    """Boond opportunity that this lead is the prospect of."""
    links = await asyncio.to_thread(store.links_of, lead)
    return next((link.boond for link in links if link.boond.kind == "opportunity"), None)


async def _read_lead(reader: PartnerCentralReader, source: Ref) -> Lead:
    if source.system is not System.PARTNER_CENTRAL or source.kind != "lead":
        raise ToolError("source attendue : un lead Partner Central (pc#lead#…)")
    try:
        return Lead.from_engagement(await asyncio.to_thread(reader.get_lead, source.id))
    except (ClientError, BotoCoreError) as error:
        raise ToolError(f"lecture du lead impossible : {error}") from error


async def _chosen(client: ToolCaller, lead: Lead, company: str | None) -> Candidate[Ref] | None:
    """Boond company chosen: Claude's, none (``new``) or the most certain one found."""
    if company == NEW_COMPANY:
        return None
    if company:
        ref = parse_ref(company)
        if ref.system is not System.BOOND or ref.kind != "company":
            raise ToolError("company attendu : une société Boond (boond#company#…) ou new")
        facts = await company_facts(client, ref)
        return Candidate(ref, facts, score(lead.facts, facts))
    found = await find_companies(client, lead.facts)
    return found[0] if found else None


def lead_tools_for(
    proposals: Proposals, reader: PartnerCentralReader, client: ToolCaller
) -> list[BetaAsyncFunctionTool[Any]]:
    """Leads to write in Boond: reading of the candidates, and proposal."""
    store = proposals.store

    @beta_async_tool
    async def lead_candidates(limit: int = 10) -> str:
        """Leads Partner Central pas encore dans Boond, les plus récemment modifiés d'abord.

        Écarte les leads déjà rattachés à une société Boond et ceux dont la
        création est déjà décidée. Pour chacun : client, contact, besoin,
        enrichissement AWS, motion recommandée (déduite de l'enrichissement) et
        sociétés Boond proches (boond_matches, avec un score de 0 à 1 ; certain
        quand le rapprochement est sûr). pending_version est la version d'une
        proposition en attente du commercial : le lead a changé depuis.
        aws_invitations_pending compte les leads envoyés par AWS pas encore
        acceptés dans Partner Central (le commercial les accepte lui-même).

        Args:
            limit: nombre maximal de leads, de 1 à 100.
        """
        try:
            summaries = await asyncio.to_thread(reader.list_leads)
            found = await asyncio.to_thread(unhandled_leads, store, summaries, bounded(limit))
            invitations = await asyncio.to_thread(reader.list_lead_invitations)
            leads = []
            for candidate in found:
                lead = Lead.from_engagement(
                    await asyncio.to_thread(reader.get_lead, candidate.lead.id)
                )
                matches = await find_companies(client, lead.facts)
                leads.append(
                    {
                        "source": candidate.lead.key,
                        "version": lead.version,
                        "pending_version": candidate.pending_version,
                        **_brief(lead),
                        "boond_matches": [_match(m) for m in matches[:MAX_MATCHES]],
                    }
                )
        except (ClientError, BotoCoreError, BoondReadError, MCPError) as error:
            raise ToolError(f"lecture impossible : {error}") from error
        return as_json({"aws_invitations_pending": len(invitations), "leads": leads})

    @beta_async_tool
    async def propose_lead(source: str, summary: str, company: str | None = None) -> str:
        """Propose d'écrire dans Boond un lead Partner Central : société, contact et note.

        L'outil relit le lead et choisit la société Boond : par défaut la plus
        sûre des sociétés proches, sinon une nouvelle société. Le texte posé
        dans Boond dit exactement ce qui sera écrit ; un rapprochement incertain
        y est présenté comme à confirmer par le commercial.

        Args:
            source: le lead, par exemple pc#lead#eng-….
            summary: pourquoi le reprendre dans Boond, en quelques lignes, pour le
                commercial ; il est posé dans Boond seulement.
            company: pour imposer la société Boond : boond#company#… (une société
                vue dans boond_matches), ou new pour créer une nouvelle société
                quand les sociétés proches sont d'autres entreprises (homonymes,
                filiales).
        """
        lead = await _read_lead(reader, parse_ref(source))
        from_boond = boond_source(lead.source_id) or await _followed_by(proposals.store, lead.ref)
        if from_boond is not None:
            raise ToolError(
                f"ce lead est déjà suivi dans Boond ({from_boond.key}) : rien à y reprendre"
            )
        try:
            chosen = await _chosen(client, lead, company)
        except (BoondReadError, MCPError) as error:
            raise ToolError(f"lecture Boond impossible : {error}") from error
        texts = proposals.queue.texts if proposals.queue else DEFAULT_TEXTS
        plan = plan_lines(lead, chosen, texts)
        text = "\n".join([summary.strip(), "", *plan, "", *lead.lines()])
        draft = Draft(
            Subject(lead.ref, Action.LEAD_TO_BOOND),
            lead.version,
            text,
            target=chosen.key if chosen else None,
            score=chosen.score.value if chosen else None,
        )
        return await proposals.record(draft)

    return [lead_candidates, propose_lead]
