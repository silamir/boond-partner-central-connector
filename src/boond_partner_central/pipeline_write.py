"""Writing a validated pipeline fix to ACE (``pipeline_update``).

The sync proposes a fix when the stage or the target close date of an ACE opportunity
differs from the Boond opportunity linked to it (``boond_partner_central.hygiene``). After
"ACE validé", ``request_pipeline_writes`` reads both sides again and takes the fix from
Boond, the source of truth, as it stands now:

- **nothing left to fix**: the proposal is closed without a write (``nothing_to_write``);
- **under AWS review**: ACE refuses any update while AWS reviews the opportunity, so the fix
    waits for a later run;
- **blocked**: a move to "Closed Lost" needs a reason that Boond does not give, and ACE
    refuses a target close date in the past. Nothing is written, the proposal goes into error,
    and a note in Boond tells the salesperson what to do;
- otherwise the update is requested from the AWS Partner Central agent with these fields
    only, then confirmed in Boond (second validation, ``boond_partner_central.confirmation``),
    like a declaration. The confirmation starts with what the update changes in ACE.

The prepared update may do less than the fix (the agent leaves out a stage that ACE does not
let it change), never something else (``accepts``): asked for a stage only on an opportunity
not yet submitted, the agent prepared its submission to AWS instead (``Sandbox``, 2026-12-22).
Anything else is refused at once, and a note in Boond tells the salesperson.

A fix whose confirmation expired is requested again (``to_request``).
"""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Final

from botocore.exceptions import BotoCoreError, ClientError
from mcp.shared.exceptions import MCPError

from boond_partner_central.agent.partner_central_agent import PendingWrite
from boond_partner_central.boond_records import BoondReadError, read_record
from boond_partner_central.confirmation import (
    Accept,
    Explain,
    Relay,
    nothing_to_write,
    request_confirmation,
    to_request,
)
from boond_partner_central.fields import dotted_fields, unwrap_payload
from boond_partner_central.hygiene import AceSide, BoondSide, compare
from boond_partner_central.mappings import Action, Proposal, Ref, System, TransitionRefused
from boond_partner_central.partner_central_reader import PartnerCentralReader
from boond_partner_central.review_queue import Draft, ReviewError

STAGE: Final = "LifeCycle.Stage"
CLOSE_DATE: Final = "LifeCycle.TargetCloseDate"
GAP_FIELDS: Final = {"stage": STAGE, "close_date": CLOSE_DATE}
"""ACE field fixed for each kind of gap (``boond_partner_central.hygiene.Gap``)."""

ENVELOPE: Final = frozenset({"Catalog", "Identifier", "LastModifiedDate", "ClientToken"})
"""Fields that identify the update rather than change the opportunity: not shown as changes."""

UPDATE_TOOL: Final = "update_opportunity_enhanced"
"""Tool of the AWS Partner Central agent that updates an opportunity."""

IN_REVIEW: Final = frozenset({"Submitted", "In review"})
"""AWS review statuses during which ACE refuses an update."""
CLOSED_LOST: Final = "Closed Lost"

UPDATE: Final = (
    "Dans le catalog {catalog}, mets à jour l'opportunité {identifier} : {changes}. Ne "
    "change aucun autre champ, puis demande l'approbation de la mise à jour."
)
BLOCKED: Final = {
    "closed_lost_reason": (
        "ACE demande un motif de perte, que Boond ne donne pas : fermez l'opportunité ACE "
        "vous-même dans Partner Central, avec son motif."
    ),
    "close_date_past": (
        "La date de clôture de l'opportunité Boond est passée, et ACE la refuse : mettez-la "
        "à jour dans Boond, l'agent proposera une nouvelle correction."
    ),
}
NOT_PREPARED: Final = (
    "Partner Central n'a pas préparé cette mise à jour telle que vous l'avez validée : rien "
    "n'a été écrit. Faites la correction vous-même dans Partner Central."
)
"""Fixes the agent does not write, by error code, with what the salesperson can do."""


def sides(proposal: Proposal) -> tuple[Ref, Ref]:
    """The Boond opportunity and the ACE opportunity of a fix, whatever its direction."""
    refs = (proposal.subject.source, proposal.target)
    boond = next(ref for ref in refs if ref is not None and ref.system is System.BOOND)
    ace = next(ref for ref in refs if ref is not None and ref.system is System.PARTNER_CENTRAL)
    return boond, ace


def fix_of(boond: BoondSide, ace: AceSide, now: datetime) -> dict[str, str]:
    """ACE fields to change so that ACE matches Boond: stage and target close date."""
    return {
        GAP_FIELDS[gap.kind]: gap.boond
        for gap in compare(boond, ace, now)
        if gap.kind in GAP_FIELDS and gap.boond
    }


def blocked(fix: Mapping[str, str], today: date) -> str | None:
    """Code of a fix the agent does not write (``BLOCKED``), if any."""
    if fix.get(STAGE) == CLOSED_LOST:
        return "closed_lost_reason"
    close = fix.get(CLOSE_DATE)
    if close and date.fromisoformat(close) < today:
        return "close_date_past"
    return None


def instruction(catalog: str, identifier: str, fix: Mapping[str, str]) -> str:
    """Update request to the Partner Central agent: the fixed fields, nothing else."""
    changes = " ; ".join(f"{path} = « {value} »" for path, value in fix.items())
    return UPDATE.format(catalog=catalog, identifier=identifier, changes=changes)


def accepts(identifier: str, fix: Mapping[str, str]) -> Accept:
    """A single update of ``identifier`` that writes part of ``fix`` and nothing else."""

    def accept(writes: list[PendingWrite]) -> bool:
        if len(writes) != 1 or writes[0].tool != UPDATE_TOOL:
            return False
        payload = unwrap_payload(writes[0].parameters)
        if not isinstance(payload, dict) or payload.get("Identifier") != identifier:
            return False
        changes = {
            path: value
            for path, value in dotted_fields(payload)
            if path.split(".")[0] not in ENVELOPE
        }
        return bool(changes) and all(fix.get(path) == value for path, value in changes.items())

    return accept


def explain_changes(identifier: str, current: Mapping[str, Any], fix: Mapping[str, str]) -> Explain:
    """What the prepared update changes in ACE, and any gap with the validated fix."""
    before = dict(dotted_fields(current))

    def explain(written: Any) -> list[str]:
        after = dict(dotted_fields(written))
        lines = [
            f"- {path} : {before.get(path) or '(vide)'} → {value}"
            for path, value in after.items()
            if before.get(path) != value and path.split(".")[0] not in ENVELOPE
        ]
        lines += [
            f"- attention : {path} demandé « {wanted} », préparé « {after.get(path, '(absent)')} »"
            for path, wanted in fix.items()
            if after.get(path) != wanted
        ]
        heading = f"Changements dans l'opportunité ACE {identifier} :"
        return [heading, *(lines or ["- aucun"]), ""]

    return explain


def report_lines(identifier: str, opportunity: Mapping[str, Any] | None) -> list[str]:
    """Note posted on the Boond opportunity once ACE matches it."""
    life_cycle = (opportunity or {}).get("LifeCycle") or {}
    stage = life_cycle.get("Stage") or "inconnue"
    close = str(life_cycle.get("TargetCloseDate") or "inconnue")[:10]
    review = life_cycle.get("ReviewStatus") or "inconnu"
    return [
        f"Co-sell AWS · correction de pipeline · opportunité ACE {identifier}",
        "Correction validée dans Boond : l'agent Boond Co-sell Copilot a écrit dans ACE ce que "
        "vous avez confirmé, ou rien si ACE était déjà à jour.",
        f"Dans ACE : étape {stage} · date de clôture visée {close} · statut de revue AWS {review}.",
    ]


@dataclass
class PipelineWrites:
    requested: list[str] = field(default_factory=list)
    """Updates requested from Partner Central, waiting for confirmation in Boond."""
    aligned: list[str] = field(default_factory=list)
    """Fixes already in ACE: closed without a write."""
    waiting: list[str] = field(default_factory=list)
    """ACE opportunity under AWS review: the fix stays validated, for a later run."""
    blocked: list[str] = field(default_factory=list)
    """Fixes the agent does not write (``BLOCKED``): a note in Boond says why."""
    failed: list[str] = field(default_factory=list)
    """Update not prepared as asked by Partner Central, or its confirmation not posted."""
    retry: list[str] = field(default_factory=list)
    """Read failed: the proposal stays as it is, for the next run."""


@dataclass(frozen=True)
class _Writer:
    relay: Relay
    reader: PartnerCentralReader
    catalog: str
    states: Mapping[int, str]
    now: datetime
    done: PipelineWrites

    async def handle(self, proposal: Proposal) -> None:
        described = proposal.subject.describe(proposal.version)
        boond_ref, ace_ref = sides(proposal)
        try:
            data = await read_record(
                self.relay.queue.client, "boond_opportunities_information", boond_ref.id
            )
            current = await asyncio.to_thread(self.reader.get_opportunity, ace_ref.id)
        except (BoondReadError, MCPError, ClientError, BotoCoreError):
            self.done.retry.append(described)
            return
        fix = fix_of(
            BoondSide.from_record(boond_ref, data, self.states),
            AceSide.from_summary(current),
            self.now,
        )
        if not fix:
            await nothing_to_write(self.relay, proposal)
            self.done.aligned.append(described)
            return
        if (current.get("LifeCycle") or {}).get("ReviewStatus") in IN_REVIEW:
            self.done.waiting.append(described)
            return
        code = blocked(fix, self.now.date())
        if code is not None:
            await asyncio.to_thread(
                self.relay.store.mark_error, proposal.subject, proposal.version, code
            )
            await self._not_updated(proposal, ace_ref, BLOCKED[code])
            self.done.blocked.append(described)
            return
        action = await request_confirmation(
            self.relay,
            proposal,
            instruction(self.catalog, ace_ref.id, fix),
            explain=explain_changes(ace_ref.id, current, fix),
            accept=accepts(ace_ref.id, fix),
        )
        if action is None:
            await self._not_updated(proposal, ace_ref, NOT_PREPARED)
            self.done.failed.append(described)
            return
        self.done.requested.append(described)

    async def _not_updated(self, proposal: Proposal, ace: Ref, why: str) -> None:
        """Note in Boond: the ACE opportunity was not updated, and what to do."""
        queue = self.relay.queue
        lines = [f"Co-sell AWS · opportunité ACE {ace.id} non mise à jour", why]
        draft = Draft(proposal.subject, proposal.version, "report", proposal.target)
        try:
            anchor = await queue.anchor_for(draft, self.relay.validator)
            await queue.post_report(anchor, lines)
        except (ReviewError, MCPError):
            return  # the error stays recorded; the note is only information


async def request_pipeline_writes(
    relay: Relay,
    reader: PartnerCentralReader,
    catalog: str,
    states: Mapping[int, str],
    now: datetime,
) -> PipelineWrites:
    """Request the update of ACE for each pipeline fix validated in Boond.

    ``states`` gives the ACE stage of each Boond state (``Settings.boond_states``).
    """
    pending = await asyncio.to_thread(to_request, relay.store)
    writer = _Writer(relay, reader, catalog, states, now, PipelineWrites())
    for proposal in pending:
        if proposal.subject.action is not Action.PIPELINE_UPDATE:
            continue
        try:
            await writer.handle(proposal)
        except TransitionRefused:
            continue  # the proposal changed since it was read: it waits for the next run
    return writer.done
