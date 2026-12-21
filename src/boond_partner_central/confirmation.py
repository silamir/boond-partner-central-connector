"""Validation n° 2 : confirmer dans Boond l'écriture demandée à Partner Central (AGT-04).

Une proposition validée dans Boond (``boond_partner_central.review``) n'est pas encore écrite.
L'écriture est demandée à l'agent MCP Partner Central d'AWS, qui la prépare et
attend une approbation (``requires_approval``). ``request_confirmation`` recopie
alors dans une seconde action Boond ce que Partner Central va écrire exactement,
avec le flag « ACE à confirmer », et note dans la table la session et les
appels d'outil en attente (état ``confirming``).

Le commercial remplace ce flag par « ACE confirmé », ou par « ACE refusé » avec
le motif. Au run suivant, ``sync_confirmations`` reprend la session Partner
Central et y répond : l'écriture n'est approuvée qu'après « ACE confirmé ».
Une session Partner Central dure 48 heures : sans réponse avant
``CONFIRMATION_TTL``, la demande est close en erreur (``confirmation_expired``)
et l'écriture devra être demandée de nouveau.

Décision et parcours : ``docs/decisions/agt-04-validation-n2.md``.
"""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from mcp.shared.exceptions import MCPError

from boond_partner_central.agent.partner_central_agent import (
    Decision,
    PartnerCentralAgent,
    PartnerCentralAgentError,
    PendingWrite,
    Reply,
    Status,
)
from boond_partner_central.fields import draft_gaps, field_lines, unwrap_payload
from boond_partner_central.mappings import (
    Action,
    Confirmation,
    MappingStore,
    Proposal,
    Ref,
    State,
    TransitionRefused,
)
from boond_partner_central.review_queue import BoondReviewQueue, Draft, ReviewError, Verdict

CONFIRMATION_TTL = timedelta(hours=47)
"""Délai de confirmation, sous les 48 heures d'une session Partner Central."""

REFUSAL = "Écriture refusée par le commercial dans Boond (validation n° 2)."

TargetOf = Callable[[Proposal, Reply], Ref | None]
"""Objet écrit, d'après la proposition et la réponse finale de Partner Central."""

AfterWrite = Callable[[Proposal, Ref], Awaitable[None]]
"""Ce qui suit une écriture notée dans la table, par exemple son report dans Boond."""

FollowUp = Callable[[Proposal, Ref], str | None]
"""Écriture suivante à demander dans la même session une fois ``Ref`` écrit, ou ``None``.

Par exemple la soumission à AWS d'une opportunité qui vient d'être créée : elle
a sa propre confirmation dans Boond. Une seule étape suivante par proposition.
"""

LINK_ONLY = frozenset({Action.OPPORTUNITY_TO_ACE})
"""Actions dont un rapprochement validé n'écrit rien dans Partner Central."""


def known_target(proposal: Proposal, reply: Reply) -> Ref | None:
    """Cible déjà connue de la proposition (mise à jour d'un objet existant)."""
    return proposal.target


def render_writes(
    writes: list[PendingWrite], expected: Mapping[str, Any] | None = None
) -> list[str]:
    """Écritures en attente, champ par champ, pour le commercial.

    ``expected`` est le brouillon validé à la validation n° 1 : ses écarts avec
    la première écriture préparée par Partner Central sont montrés d'abord.
    """
    first = writes[0] if writes else None
    lines = (
        draft_gaps(dict(expected), unwrap_payload(first.parameters)) if expected and first else []
    )
    for write in writes:
        lines += [
            f"Écriture Partner Central : {write.tool}",
            *field_lines(unwrap_payload(write.parameters)),
        ]
    return lines


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Relay:
    """Ce que le relais de la validation n° 2 relie : la table, Boond et Partner Central."""

    store: MappingStore
    queue: BoondReviewQueue
    partner_central: PartnerCentralAgent
    validator: Ref | None
    """Ressource Boond où poser une confirmation sans fiche Boond (nouveau lead)."""
    now: Callable[[], datetime] = _now
    after_write: AfterWrite | None = None
    follow_up: FollowUp | None = None


async def request_confirmation(
    relay: Relay,
    proposal: Proposal,
    instruction: str,
    expected: Mapping[str, Any] | None = None,
) -> Ref | None:
    """Demande l'écriture de ``proposal`` à Partner Central et pose sa confirmation dans Boond.

    ``expected`` est le brouillon validé, pour montrer ses écarts avec ce que
    Partner Central va écrire. Renvoie l'action Boond de confirmation, ou
    ``None`` si la demande échoue : la proposition passe alors en erreur, avec
    un code court.
    """
    if proposal.state not in (State.VALIDATED, State.ERROR):
        raise ValueError(f"{proposal.subject.describe(proposal.version)} : pas validée")
    subject, version = proposal.subject, proposal.version
    reply = await relay.partner_central.resume(None).request_write(instruction)
    if reply.status is not Status.REQUIRES_APPROVAL or not reply.pending:
        code = "pc_error" if reply.status is Status.ERROR else "no_write_requested"
        await asyncio.to_thread(relay.store.mark_error, subject, version, code)
        return None
    try:
        return await _post(relay, proposal, reply, expected)
    except (ReviewError, ValueError):
        await asyncio.to_thread(relay.store.mark_error, subject, version, "confirmation_not_posted")
        return None


async def link_without_write(relay: Relay, proposal: Proposal, found: Ref | None = None) -> bool:
    """Rapprochement validé : rien à écrire dans Partner Central, le lien est noté.

    Seulement pour une proposition validée (``LINK_ONLY``) qui désigne déjà son
    objet ACE, ou dont l'objet existe déjà dans ACE (``found``, par exemple une
    opportunité qui porte l'identifiant Boond) : la validation n° 2 ne porte
    que sur une écriture dans Partner Central, et il n'y en a aucune ici.
    """
    target = proposal.target or found
    if proposal.state is not State.VALIDATED or target is None:
        return False
    if proposal.subject.action not in LINK_ONLY:
        return False
    await asyncio.to_thread(relay.store.mark_written, proposal.subject, proposal.version, target)
    await _after_write(relay, proposal, target)
    return True


async def _after_write(relay: Relay, proposal: Proposal, target: Ref) -> bool:
    """Suite d'une écriture ; ``False`` si elle échoue (l'écriture reste notée)."""
    if relay.after_write is None:
        return True
    try:
        await relay.after_write(proposal, target)
    except (ReviewError, MCPError, ValueError):
        return False
    return True


async def _post(
    relay: Relay,
    proposal: Proposal,
    reply: Reply,
    expected: Mapping[str, Any] | None = None,
    created: Ref | None = None,
) -> Ref:
    """Pose dans Boond les écritures en attente de ``reply`` et note leur confirmation."""
    subject, version = proposal.subject, proposal.version
    draft = Draft(subject, version, "confirmation", proposal.target)
    anchor = await relay.queue.anchor_for(draft, relay.validator)
    action = await relay.queue.post_confirmation(
        subject, version, anchor, render_writes(reply.pending, expected)
    )
    confirmation = Confirmation(
        action=action,
        session_id=reply.session_id,
        tool_use_ids=tuple(write.tool_use_id for write in reply.pending),
        requested_at=relay.now().isoformat(timespec="seconds"),
        created=created,
    )
    await asyncio.to_thread(relay.store.await_confirmation, subject, version, confirmation)
    return action


@dataclass
class Confirmations:
    written: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)
    expired: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    unreported: list[str] = field(default_factory=list)
    """Écritures faites mais pas reportées dans Boond."""
    incomplete: list[str] = field(default_factory=list)
    """Écrites, mais l'étape suivante (la soumission) n'a pas pu être faite."""
    pending: int = 0


@dataclass
class _Sync:
    relay: Relay
    target_of: TargetOf
    now: datetime
    done: Confirmations = field(default_factory=Confirmations)
    closing: list[Ref] = field(default_factory=list)

    async def handle(
        self, proposal: Proposal, confirmation: Confirmation, verdict: Verdict
    ) -> None:
        described = proposal.subject.describe(proposal.version)
        if verdict is Verdict.PENDING:
            if self.now - datetime.fromisoformat(confirmation.requested_at) < CONFIRMATION_TTL:
                self.done.pending += 1
                return
            await self._fail(proposal, confirmation, "confirmation_expired", self.done.expired)
            return
        self.closing.append(confirmation.action)
        session = self.relay.partner_central.resume(confirmation.session_id)
        if verdict is Verdict.REFUSED:
            await self._reject(session, confirmation)
            self.done.refused.append(described)
            if confirmation.created is not None:
                # L'étape refusée suit une création faite : le lien reste vrai.
                await self._write(proposal, confirmation.created, self.done.incomplete)
                return
            actor = f"boond:action:{confirmation.action.id}"
            await asyncio.to_thread(
                self.relay.store.refuse, proposal.subject, proposal.version, actor
            )
            return
        try:
            reply = await self._approve(session, confirmation)
        except (PartnerCentralAgentError, MCPError):
            await self._fail(proposal, confirmation, "confirmation_failed", self.done.failed)
            return
        await self._settle(proposal, confirmation, reply)

    async def _settle(self, proposal: Proposal, confirmation: Confirmation, reply: Reply) -> None:
        """Après approbation : écrit, nouvelle confirmation à demander, ou échec."""
        if reply.status is Status.REQUIRES_APPROVAL and reply.pending:
            await self._ask_again(proposal, confirmation, reply, confirmation.created)
            return
        target = confirmation.created
        if target is None and reply.status is Status.COMPLETE:
            target = await asyncio.to_thread(self.target_of, proposal, reply)
        if target is None:
            code = "write_failed" if reply.status is not Status.COMPLETE else "target_unknown"
            await self._fail(proposal, confirmation, code, self.done.failed)
            return
        if confirmation.created is None and await self._follow(proposal, confirmation, target):
            return
        await self._write(proposal, target, self.done.written)

    async def _follow(self, proposal: Proposal, confirmation: Confirmation, target: Ref) -> bool:
        """Demande l'étape suivante de ``target`` ; ``True`` si sa confirmation est posée."""
        follow_up = self.relay.follow_up
        instruction = await asyncio.to_thread(follow_up, proposal, target) if follow_up else None
        if instruction is None:
            return False
        session = self.relay.partner_central.resume(confirmation.session_id)
        try:
            reply = await session.request_write(instruction)
        except (PartnerCentralAgentError, MCPError):
            reply = None
        if reply is None or reply.status is not Status.REQUIRES_APPROVAL or not reply.pending:
            await self._write(proposal, target, self.done.incomplete)
            return True
        await self._ask_again(proposal, confirmation, reply, target)
        return True

    async def _ask_again(
        self, proposal: Proposal, confirmation: Confirmation, reply: Reply, created: Ref | None
    ) -> None:
        try:
            await _post(self.relay, proposal, reply, created=created)
        except (ReviewError, ValueError):
            if created is not None:
                await self._write(proposal, created, self.done.incomplete)
                return
            await self._fail(proposal, confirmation, "confirmation_not_posted", self.done.failed)
            return
        self.done.pending += 1

    async def _write(self, proposal: Proposal, target: Ref, bucket: list[str]) -> None:
        """Note l'écriture de ``target`` et la reporte."""
        described = proposal.subject.describe(proposal.version)
        await asyncio.to_thread(
            self.relay.store.mark_written, proposal.subject, proposal.version, target
        )
        bucket.append(described)
        if not await _after_write(self.relay, proposal, target):
            self.done.unreported.append(described)

    async def _approve(self, session: PartnerCentralAgent, confirmation: Confirmation) -> Reply:
        first, *others = confirmation.tool_use_ids  # jamais vide (``Confirmation``)
        reply = await session.answer(first, Decision.APPROVE)
        for tool_use_id in others:
            reply = await session.answer(tool_use_id, Decision.APPROVE)
        return reply

    async def _reject(self, session: PartnerCentralAgent, confirmation: Confirmation) -> None:
        # Le refus vaut dans la table même si la session Partner Central a expiré.
        for tool_use_id in confirmation.tool_use_ids:
            try:
                await session.answer(tool_use_id, Decision.REJECT, REFUSAL)
            except (PartnerCentralAgentError, MCPError):
                return

    async def _fail(
        self, proposal: Proposal, confirmation: Confirmation, code: str, bucket: list[str]
    ) -> None:
        if confirmation.action not in self.closing:
            self.closing.append(confirmation.action)
        bucket.append(proposal.subject.describe(proposal.version))
        if confirmation.created is not None:
            # L'étape en échec suit une création faite : le lien reste vrai.
            await self._write(proposal, confirmation.created, self.done.incomplete)
            return
        await asyncio.to_thread(
            self.relay.store.mark_error, proposal.subject, proposal.version, code
        )


async def sync_confirmations(relay: Relay, target_of: TargetOf = known_target) -> Confirmations:
    """Reporte les confirmations données dans Boond, et répond à Partner Central.

    Toutes les réponses sont données avant de toucher aux flags : un échec de
    Boond à ce moment ne laisse aucune confirmation de côté.
    """
    waiting = await asyncio.to_thread(lambda: list(relay.store.in_state(State.CONFIRMING)))
    awaiting = [(p, p.confirmation) for p in waiting if p.confirmation is not None]
    verdicts = await relay.queue.verdicts([c.action for _, c in awaiting], confirmation=True)
    sync = _Sync(relay, target_of, relay.now())
    for proposal, confirmation in awaiting:
        verdict = verdicts.get(confirmation.action, Verdict.PENDING)
        try:
            await sync.handle(proposal, confirmation, verdict)
        except TransitionRefused:
            continue  # la proposition a changé depuis la lecture : rien à reporter
    await relay.queue.close(sync.closing, confirmation=True)
    return sync.done
