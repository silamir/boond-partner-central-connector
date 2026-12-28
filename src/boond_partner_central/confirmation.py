"""Second validation: confirm in Boond the write requested from Partner Central.

A proposal validated in Boond (``boond_partner_central.review``) is not written yet. The
write is requested from the AWS Partner Central agent (over MCP), which prepares it and waits
for an approval (``requires_approval``). ``request_confirmation`` then copies into a second
Boond action exactly what Partner Central is going to write, with the "ACE à confirmer"
flag, and records in the table the session and the pending tool calls (``confirming``
state).

The salesperson replaces this flag with "ACE confirmé", or with "ACE refusé" and the reason.
On the next run, ``sync_confirmations`` resumes the Partner Central session and answers it:
the write is approved only after "ACE confirmé". A Partner Central session lasts 48 hours:
a confirmation still unanswered at ``CONFIRMATION_TTL``, or answered too late to be passed
on, is closed in error (``EXPIRED``). The salesperson validated the write and did not refuse
it, so the write is requested again (``to_request``), with a new confirmation in Boond.
"""

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final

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
from boond_partner_central.texts import DEFAULT_TEXTS, Texts

CONFIRMATION_TTL = timedelta(hours=47)
"""Time allowed for a confirmation, under the 48 hours of a Partner Central session."""

EXPIRED: Final = "confirmation_expired"
"""Error of a confirmation not passed on to Partner Central in time: requested again."""

REFUSAL = "Écriture refusée par le commercial dans Boond (validation n° 2)."

NOT_AS_ASKED: Final = "write_not_as_asked"
"""Error of a request whose prepared writes are not the ones asked (``Accept``)."""
NOT_AS_ASKED_REFUSAL: Final = "Écriture refusée d'office : ce n'est pas l'écriture demandée."

TargetOf = Callable[[Proposal, Reply], Ref | None]
"""Written object, from the proposal and the final reply of Partner Central."""

Explain = Callable[[Any], list[str]]
"""Lines shown before the writes, from the fields of the first one (gaps, changes)."""

Accept = Callable[[list[PendingWrite]], bool]
"""Whether the writes Partner Central prepared are the ones asked; if not, they are refused."""

AfterWrite = Callable[[Proposal, Ref], Awaitable[None]]
"""What follows a write recorded in the table, for example reporting it in Boond."""

FollowUp = Callable[[Proposal, Ref], str | None]
"""Next write to request in the same session once ``Ref`` is written, or ``None``.

For example the submission to AWS of an opportunity that has just been created: it has its
own confirmation in Boond. Only one next step per proposal.
"""

LINK_ONLY = frozenset({Action.OPPORTUNITY_TO_ACE})
"""Actions for which a validated match writes nothing to Partner Central."""

ALREADY_DONE = frozenset({Action.PIPELINE_UPDATE})
"""Actions whose validated change may already be in Partner Central when it is written."""


def known_target(proposal: Proposal, reply: Reply) -> Ref | None:
    """Target already known from the proposal (update of an existing object)."""
    return proposal.target


def render_writes(
    writes: list[PendingWrite], explain: Explain | None = None, texts: Texts = DEFAULT_TEXTS
) -> list[str]:
    """Pending writes, field by field, for the salesperson.

    ``explain`` gives lines to show first, from the first write prepared by Partner Central:
    its gaps with the draft validated at the first validation (``gaps_with``), or the
    changes an update makes.
    """
    first = writes[0] if writes else None
    lines = explain(unwrap_payload(first.parameters)) if explain and first else []
    for write in writes:
        lines += [
            texts.fill(texts.write, tool=write.tool),
            *field_lines(unwrap_payload(write.parameters)),
        ]
    return lines


def gaps_with(expected: Mapping[str, Any], texts: Texts = DEFAULT_TEXTS) -> Explain:
    """Gaps of the prepared write with the validated draft ``expected``."""
    return lambda written: draft_gaps(dict(expected), written, texts)


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Relay:
    """What the second validation relay connects: the table, Boond and Partner Central."""

    store: MappingStore
    queue: BoondReviewQueue
    partner_central: PartnerCentralAgent
    validator: Ref | None
    """Boond resource on which to post a confirmation that has no Boond record (new lead)."""
    now: Callable[[], datetime] = _now
    after_write: AfterWrite | None = None
    follow_up: FollowUp | None = None


async def request_confirmation(
    relay: Relay,
    proposal: Proposal,
    instruction: str,
    explain: Explain | None = None,
    accept: Accept = lambda writes: True,
) -> Ref | None:
    """Request the write of ``proposal`` from Partner Central and post its confirmation in Boond.

    ``explain`` gives the lines shown before the writes (``render_writes``), for example the
    gaps with the validated draft. Writes that ``accept`` turns down are refused at once in
    Partner Central: nothing is posted in Boond (``NOT_AS_ASKED``). Return the Boond
    confirmation action, or ``None`` if the request fails: the proposal then goes into
    error, with a short code.
    """
    if proposal.state not in (State.VALIDATED, State.ERROR):
        raise ValueError(f"{proposal.subject.describe(proposal.version)} : pas validée")
    subject, version = proposal.subject, proposal.version
    reply = await relay.partner_central.resume(None).request_write(instruction)
    if reply.status is not Status.REQUIRES_APPROVAL or not reply.pending:
        code = "pc_error" if reply.status is Status.ERROR else "no_write_requested"
        await asyncio.to_thread(relay.store.mark_error, subject, version, code)
        return None
    if not accept(reply.pending):
        session = relay.partner_central.resume(reply.session_id)
        ids = [write.tool_use_id for write in reply.pending]
        await _refuse(session, ids, NOT_AS_ASKED_REFUSAL)
        await asyncio.to_thread(relay.store.mark_error, subject, version, NOT_AS_ASKED)
        return None
    try:
        return await _post(relay, proposal, reply, explain=explain)
    except (ReviewError, ValueError):
        await asyncio.to_thread(relay.store.mark_error, subject, version, "confirmation_not_posted")
        return None


async def _refuse(session: PartnerCentralAgent, tool_use_ids: Iterable[str], message: str) -> None:
    """Refuse pending writes; a refusal holds even if the Partner Central session is gone."""
    for tool_use_id in tool_use_ids:
        try:
            await session.answer(tool_use_id, Decision.REJECT, message)
        except (PartnerCentralAgentError, MCPError):
            return


def to_request(store: MappingStore) -> list[Proposal]:
    """Proposals whose write is to be requested from Partner Central, oldest first.

    The validated ones, and those whose confirmation expired (``EXPIRED``): the write is
    requested again. Other errors (incomplete draft, write refused by Partner Central) are
    not retried.
    """
    validated = list(store.in_state(State.VALIDATED))
    expired = [p for p in store.in_state(State.ERROR) if p.error_code == EXPIRED]
    return sorted([*validated, *expired], key=lambda proposal: proposal.updated_at)


async def link_without_write(relay: Relay, proposal: Proposal, found: Ref | None = None) -> bool:
    """Validated match: nothing to write to Partner Central, the link is recorded.

    Only for a validated proposal (``LINK_ONLY``), or one whose confirmation expired, that
    already points to its ACE object, or whose object already exists in ACE (``found``, for
    example an opportunity that carries the Boond ID): the second validation only covers a
    write to Partner Central, and there is none here.
    """
    if proposal.subject.action not in LINK_ONLY:
        return False
    return await _close(relay, proposal, proposal.target or found)


async def nothing_to_write(relay: Relay, proposal: Proposal) -> bool:
    """Validated change that Partner Central already carries: closed without a write.

    Only for a validated proposal (``ALREADY_DONE``), or one whose confirmation expired, that
    points to its Partner Central object: for example a pipeline fix whose gap is gone. As
    for a match, the second validation only covers a write, and there is none here.
    """
    if proposal.subject.action not in ALREADY_DONE:
        return False
    return await _close(relay, proposal, proposal.target)


async def _close(relay: Relay, proposal: Proposal, target: Ref | None) -> bool:
    if proposal.state not in (State.VALIDATED, State.ERROR) or target is None:
        return False
    await asyncio.to_thread(relay.store.mark_written, proposal.subject, proposal.version, target)
    await _after_write(relay, proposal, target)
    return True


async def _after_write(relay: Relay, proposal: Proposal, target: Ref) -> bool:
    """Follow-up of a write; ``False`` if it fails (the write stays recorded)."""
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
    created: Ref | None = None,
    explain: Explain | None = None,
) -> Ref:
    """Post in Boond the pending writes of ``reply`` and record their confirmation."""
    subject, version = proposal.subject, proposal.version
    draft = Draft(subject, version, "confirmation", proposal.target)
    anchor = await relay.queue.anchor_for(draft, relay.validator)
    writes = render_writes(reply.pending, explain, relay.queue.texts)
    action = await relay.queue.post_confirmation(subject, version, anchor, writes)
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
    """Writes done but not reported in Boond."""
    incomplete: list[str] = field(default_factory=list)
    """Written, but the next step (the submission) could not be done."""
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
        late = self.now - datetime.fromisoformat(confirmation.requested_at) >= CONFIRMATION_TTL
        if verdict is Verdict.PENDING and not late:
            self.done.pending += 1
            return
        if verdict is not Verdict.REFUSED and late:
            # Unanswered, or confirmed too late: the Partner Central session is over.
            await self._fail(proposal, confirmation, EXPIRED, self.done.expired)
            return
        self.closing.append(confirmation.action)
        session = self.relay.partner_central.resume(confirmation.session_id)
        if verdict is Verdict.REFUSED:
            await _refuse(session, confirmation.tool_use_ids, REFUSAL)
            self.done.refused.append(described)
            if confirmation.created is not None:
                # The refused step follows a completed creation: the link stays valid.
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
        """After approval: written, new confirmation to request, or failure."""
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
        """Request the next step for ``target``; ``True`` if its confirmation is posted."""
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
        """Record the write of ``target`` and report it."""
        described = proposal.subject.describe(proposal.version)
        await asyncio.to_thread(
            self.relay.store.mark_written, proposal.subject, proposal.version, target
        )
        bucket.append(described)
        if not await _after_write(self.relay, proposal, target):
            self.done.unreported.append(described)

    async def _approve(self, session: PartnerCentralAgent, confirmation: Confirmation) -> Reply:
        first, *others = confirmation.tool_use_ids  # never empty (``Confirmation``)
        reply = await session.answer(first, Decision.APPROVE)
        for tool_use_id in others:
            reply = await session.answer(tool_use_id, Decision.APPROVE)
        return reply

    async def _fail(
        self, proposal: Proposal, confirmation: Confirmation, code: str, bucket: list[str]
    ) -> None:
        if confirmation.action not in self.closing:
            self.closing.append(confirmation.action)
        bucket.append(proposal.subject.describe(proposal.version))
        if confirmation.created is not None:
            # The failed step follows a completed creation: the link stays valid.
            await self._write(proposal, confirmation.created, self.done.incomplete)
            return
        await asyncio.to_thread(
            self.relay.store.mark_error, proposal.subject, proposal.version, code
        )


async def sync_confirmations(relay: Relay, target_of: TargetOf = known_target) -> Confirmations:
    """Carry over the confirmations given in Boond, and answer Partner Central.

    All answers are given before any flag is touched: a Boond failure at that point leaves
    no confirmation behind.
    """
    waiting = await asyncio.to_thread(lambda: list(relay.store.in_state(State.CONFIRMING)))
    awaiting = [
        (p, p.confirmation)
        for p in waiting
        if p.confirmation is not None and not p.confirmation.direct
    ]
    verdicts = await relay.queue.verdicts([c.action for _, c in awaiting], confirmation=True)
    sync = _Sync(relay, target_of, relay.now())
    for proposal, confirmation in awaiting:
        verdict = verdicts.get(confirmation.action, Verdict.PENDING)
        try:
            await sync.handle(proposal, confirmation, verdict)
        except TransitionRefused:
            continue  # the proposal changed since it was read: nothing to carry over
    await relay.queue.close(sync.closing, confirmation=True)
    return sync.done
