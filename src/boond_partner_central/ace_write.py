"""Écriture dans ACE d'une opportunité Boond validée (ACE-03).

Après la validation n° 1 dans Boond, ``request_ace_writes`` traite chaque
déclaration validée. Un **rapprochement** (l'opportunité existe déjà dans ACE)
n'écrit rien dans Partner Central : le lien est noté dans la table et reporté
dans Boond. Une **nouvelle opportunité** est reconstruite depuis Boond et les
choix de Claude gardés dans la table (``boond_partner_central.ace_draft``), puis demandée à
l'agent Partner Central en deux écritures, chacune confirmée dans Boond
(validation n° 2, ``boond_partner_central.confirmation``) : la création, dont la confirmation
montre les écarts avec le brouillon validé, puis la soumission à AWS
(``follow_ups``), sans mise à jour entre les deux (une mise à jour empêcherait
la soumission).

L'agent Partner Central refuse de créer une opportunité tant qu'il n'a pas
cherché de brouillon existant pour ce client ; la demande lui fait faire cette
vérification avant de demander l'approbation. Il retire de la création le
contact, ``NationalSecurity``, ``Marketing`` et l'étape : ACE applique alors ses
valeurs par défaut (``No``, ``None``, ``Prospect``), et le contact manque
(constaté le 17/12/2026, montré au commercial comme écart).

Une opportunité ACE qui porte déjà l'identifiant Boond (``AO…``) n'est jamais
recréée : elle est rapprochée. Après l'écriture, l'opportunité ACE est
retrouvée par cet identifiant, notée dans la table et reportée dans Boond par
une note sur l'opportunité, avec son statut de revue AWS.
"""

import asyncio
import json
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Final

from botocore.exceptions import BotoCoreError, ClientError
from mcp.shared.exceptions import MCPError

from boond_partner_central.ace_draft import (
    DEFAULT_SOLUTION,
    AceChoices,
    AceDraft,
    BoondFacts,
    partner_identifier,
    read_facts,
)
from boond_partner_central.agent.partner_central_agent import Reply
from boond_partner_central.boond_records import BoondReadError
from boond_partner_central.confirmation import (
    AfterWrite,
    FollowUp,
    Relay,
    TargetOf,
    known_target,
    link_without_write,
    request_confirmation,
)
from boond_partner_central.mappings import (
    Action,
    Proposal,
    Ref,
    State,
    TransitionRefused,
    partner_central,
)
from boond_partner_central.partner_central_reader import PartnerCentralReader
from boond_partner_central.review_queue import BoondReviewQueue, Draft

INSTRUCTION: Final = (
    "Dans le catalog {catalog}, crée une nouvelle opportunité avec exactement les champs "
    "JSON ci-dessous (requête CreateOpportunity), sans rien ajouter, retirer ni modifier. "
    "Fais d'abord la vérification des brouillons existants pour ce client, puis demande "
    "l'approbation de la création. Ne la soumets pas encore : la soumission sera demandée "
    "ensuite.\n\n{payload}"
)
SUBMISSION: Final = (
    "Dans le catalog {catalog}, soumets maintenant à AWS l'opportunité {identifier} en "
    "co-sell avec une visibilité complète (Full), sans la modifier avant : une mise à "
    "jour l'empêcherait d'être soumise."
)
PENDING_SUBMISSION: Final = "Pending Submission"
SCAN_LIMIT: Final = 200
"""Opportunités ACE parcourues, des plus récentes aux plus anciennes, pour en retrouver une."""
_OPPORTUNITY_ID = re.compile(r"\bO\d{6,}\b")


def instruction(draft: AceDraft) -> str:
    """Demande d'écriture à l'agent Partner Central pour ``draft``."""
    return INSTRUCTION.format(
        catalog=draft.catalog,
        payload=json.dumps(expected_fields(draft), ensure_ascii=False, indent=1),
    )


def expected_fields(draft: AceDraft) -> dict[str, Any]:
    """Champs que Partner Central doit écrire : le brouillon, sans le catalog."""
    return {key: value for key, value in draft.payload().items() if key != "Catalog"}


def find_in_ace(reader: PartnerCentralReader, identifier: str, hint: str = "") -> Ref | None:
    """Opportunité ACE qui porte ``identifier`` (``AO…``).

    Les opportunités citées par ``hint`` (la réponse de Partner Central) sont
    vérifiées d'abord ; sinon, les plus récentes du catalog.
    """
    for candidate in dict.fromkeys(_OPPORTUNITY_ID.findall(hint)):
        try:
            opportunity = reader.get_opportunity(candidate)
        except (ClientError, BotoCoreError):
            continue
        if opportunity.get("PartnerOpportunityIdentifier") == identifier:
            return partner_central("opportunity", candidate)
    for summary in reader.list_opportunities(limit=SCAN_LIMIT):
        if summary.get("PartnerOpportunityIdentifier") == identifier:
            return partner_central("opportunity", summary["Id"])
    return None


def _creates(proposal: Proposal) -> bool:
    return proposal.subject.action is Action.OPPORTUNITY_TO_ACE and proposal.target is None


def targets(reader: PartnerCentralReader) -> TargetOf:
    """Objet écrit : l'opportunité créée, retrouvée par son identifiant Boond, sinon la cible."""

    def target_of(proposal: Proposal, reply: Reply) -> Ref | None:
        if _creates(proposal):
            return find_in_ace(reader, partner_identifier(proposal.subject.source), reply.text)
        return known_target(proposal, reply)

    return target_of


def follow_ups(reader: PartnerCentralReader, catalog: str) -> FollowUp:
    """Après une création, sa soumission à AWS, si l'opportunité attend encore d'être soumise."""

    def follow_up(proposal: Proposal, target: Ref) -> str | None:
        if not _creates(proposal):
            return None
        try:
            review = reader.get_opportunity(target.id).get("LifeCycle", {}).get("ReviewStatus")
        except (ClientError, BotoCoreError):
            return None
        if review != PENDING_SUBMISSION:
            return None
        return SUBMISSION.format(catalog=catalog, identifier=target.id)

    return follow_up


def report_in_boond(
    queue: BoondReviewQueue, reader: PartnerCentralReader, catalog: str, validator: Ref | None
) -> AfterWrite:
    """Note dans Boond, sur l'opportunité, l'opportunité ACE liée et son statut de revue AWS."""

    async def report(proposal: Proposal, target: Ref) -> None:
        if proposal.subject.action is not Action.OPPORTUNITY_TO_ACE:
            return
        try:
            opportunity = await asyncio.to_thread(reader.get_opportunity, target.id)
            review = opportunity.get("LifeCycle", {}).get("ReviewStatus") or "inconnu"
        except (ClientError, BotoCoreError):
            review = "illisible"
        how = (
            "Créée par l'agent Boond Co-sell Copilot après double validation."
            if _creates(proposal)
            else "Rapprochée d'une opportunité ACE existante après validation."
        )
        lines = [
            f"Co-sell AWS · opportunité ACE {target.id}",
            f"Opportunité Boond {proposal.subject.source.id} liée à l'opportunité ACE "
            f"{target.id} (catalog {catalog}, identifiant partenaire "
            f"{partner_identifier(proposal.subject.source)}).",
            how,
            f"Statut de revue AWS : {review}.",
        ]
        draft = Draft(proposal.subject, proposal.version, "report", target)
        anchor = await queue.anchor_for(draft, validator)
        await queue.post_report(anchor, lines)

    return report


@dataclass
class AceWrites:
    requested: list[str] = field(default_factory=list)
    """Écritures demandées à Partner Central, en attente de confirmation dans Boond."""
    linked: list[str] = field(default_factory=list)
    """Rapprochements notés, sans écriture dans Partner Central."""
    failed: list[str] = field(default_factory=list)
    """Brouillon incomplet, choix manquants ou demande refusée par Partner Central."""
    retry: list[str] = field(default_factory=list)
    """Lecture impossible : la proposition reste validée, pour le run suivant."""


@dataclass(frozen=True)
class _Writer:
    relay: Relay
    reader: PartnerCentralReader
    catalog: str
    today: date
    done: AceWrites
    solution: str = DEFAULT_SOLUTION

    async def handle(self, proposal: Proposal) -> None:
        described = proposal.subject.describe(proposal.version)
        source = proposal.subject.source
        try:
            target = proposal.target or await asyncio.to_thread(
                find_in_ace, self.reader, partner_identifier(source)
            )
            facts = None if target else await read_facts(self.relay.queue.client, source)
        except (ClientError, BotoCoreError, BoondReadError, MCPError):
            self.done.retry.append(described)
            return
        if facts is None:
            # Déjà dans ACE (rapprochement validé, ou identifiant Boond retrouvé) :
            # rien à écrire dans Partner Central.
            await link_without_write(self.relay, proposal, target)
            self.done.linked.append(described)
            return
        await self._request(proposal, facts, described)

    async def _request(self, proposal: Proposal, facts: BoondFacts, described: str) -> None:
        store, subject, version = self.relay.store, proposal.subject, proposal.version
        if not proposal.ace:
            await asyncio.to_thread(store.mark_error, subject, version, "ace_choices_missing")
            self.done.failed.append(described)
            return
        draft = AceDraft(facts, AceChoices.from_item(proposal.ace), self.catalog, self.solution)
        if draft.problems(self.today):
            await asyncio.to_thread(store.mark_error, subject, version, "draft_incomplete")
            self.done.failed.append(described)
            return
        action = await request_confirmation(
            self.relay, proposal, instruction(draft), expected_fields(draft)
        )
        (self.done.requested if action else self.done.failed).append(described)


async def request_ace_writes(
    relay: Relay,
    reader: PartnerCentralReader,
    catalog: str,
    today: date,
    solution: str = DEFAULT_SOLUTION,
) -> AceWrites:
    """Demande l'écriture dans ACE de chaque déclaration validée dans Boond."""
    validated = await asyncio.to_thread(lambda: list(relay.store.in_state(State.VALIDATED)))
    writer = _Writer(relay, reader, catalog, today, AceWrites(), solution)
    for proposal in validated:
        if proposal.subject.action is not Action.OPPORTUNITY_TO_ACE:
            continue
        try:
            await writer.handle(proposal)
        except TransitionRefused:
            continue  # la proposition a changé depuis la lecture : elle attendra le run suivant
    return writer.done
