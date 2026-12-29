"""Writing a validated Boond opportunity to ACE.

After the first validation in Boond, ``request_ace_writes`` handles each validated
declaration. A **match** (the opportunity already exists in ACE) writes nothing to Partner
Central: the link is recorded in the table and reported in Boond. A **new opportunity** is
rebuilt from Boond and from Claude's choices kept in the table
(``boond_partner_central.ace_draft``), then requested from the AWS Partner Central agent in
two writes, each confirmed in Boond (second validation,
``boond_partner_central.confirmation``): the creation, whose confirmation shows the gaps
with the validated draft, then the submission to AWS (``follow_ups``), with no update in
between (an update would prevent the submission).

The Partner Central agent refuses to create an opportunity until it has searched for an
existing draft for this customer; the request makes it run this check before it asks for
approval. It removes the contact, ``NationalSecurity``, ``Marketing`` and the stage from the
creation: ACE then applies its default values (``No``, ``None``, ``Prospect``), and the
contact is missing (observed on 2026-12-17, shown to the salesperson as a gap).

An ACE opportunity that already carries the Boond ID (``AO…``) is never created again: it
is matched. After the write, the ACE opportunity is found by this ID, recorded in the table
and reported in Boond with a note on the opportunity, along with its AWS review status.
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
    gaps_with,
    known_target,
    link_without_write,
    request_confirmation,
    to_request,
)
from boond_partner_central.mappings import (
    Action,
    MappingStore,
    Proposal,
    Ref,
    TransitionRefused,
    partner_central,
)
from boond_partner_central.partner_central_reader import PartnerCentralReader
from boond_partner_central.pipeline_write import report_lines, sides
from boond_partner_central.prospect_leads import linked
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
"""ACE opportunities scanned, from the most recent to the oldest, to find one."""
_OPPORTUNITY_ID = re.compile(r"\bO\d{6,}\b")


def instruction(draft: AceDraft) -> str:
    """Write request to the Partner Central agent for ``draft``."""
    return INSTRUCTION.format(
        catalog=draft.catalog,
        payload=json.dumps(expected_fields(draft), ensure_ascii=False, indent=1),
    )


def expected_fields(draft: AceDraft) -> dict[str, Any]:
    """Fields that Partner Central must write: the draft, without the catalog."""
    return {key: value for key, value in draft.payload().items() if key != "Catalog"}


def find_in_ace(reader: PartnerCentralReader, identifier: str, hint: str = "") -> Ref | None:
    """ACE opportunity that carries ``identifier`` (``AO…``).

    The opportunities quoted in ``hint`` (the Partner Central reply) are checked first;
    otherwise, the most recent ones of the catalog.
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
    """Written object: the created opportunity, found by its Boond ID, otherwise the target."""

    def target_of(proposal: Proposal, reply: Reply) -> Ref | None:
        if _creates(proposal):
            return find_in_ace(reader, partner_identifier(proposal.subject.source), reply.text)
        return known_target(proposal, reply)

    return target_of


def follow_ups(reader: PartnerCentralReader, catalog: str) -> FollowUp:
    """After a creation, its submission to AWS, if the opportunity still waits to be submitted."""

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
    queue: BoondReviewQueue,
    reader: PartnerCentralReader,
    catalog: str,
    validator: Ref | None,
    store: MappingStore | None = None,
) -> AfterWrite:
    """Add a note on the Boond opportunity: linked ACE opportunity and AWS review status.

    For a pipeline fix, the note gives the stage and target close date now in ACE. With
    ``store``, it also names the prospect that the opportunity follows.
    """

    texts = queue.texts

    async def report(proposal: Proposal, target: Ref) -> None:
        if proposal.subject.action is Action.PIPELINE_UPDATE:
            await report_fix(proposal)
            return
        if proposal.subject.action is not Action.OPPORTUNITY_TO_ACE:
            return
        try:
            opportunity = await asyncio.to_thread(reader.get_opportunity, target.id)
            review = opportunity.get("LifeCycle", {}).get("ReviewStatus") or texts.unknown_status
        except (ClientError, BotoCoreError):
            review = texts.unreadable
        how = texts.ace_created if _creates(proposal) else texts.ace_matched
        lines = [
            texts.fill(texts.ace_heading, opportunity=target.id),
            texts.fill(
                texts.ace_linked,
                source=proposal.subject.source.id,
                opportunity=target.id,
                catalog=catalog,
                identifier=partner_identifier(proposal.subject.source),
            ),
            texts.fill(how),
            texts.fill(texts.ace_review, review=review),
        ]
        if store is not None:
            lead = await asyncio.to_thread(linked, store, proposal.subject.source, "lead")
            lines += [texts.fill(texts.prospect_followed, lead=lead.id)] if lead else []
        draft = Draft(proposal.subject, proposal.version, "report", target)
        anchor = await queue.anchor_for(draft, validator)
        await queue.post_report(anchor, lines)

    async def report_fix(proposal: Proposal) -> None:
        _, ace = sides(proposal)
        try:
            opportunity = await asyncio.to_thread(reader.get_opportunity, ace.id)
        except (ClientError, BotoCoreError):
            opportunity = None
        draft = Draft(proposal.subject, proposal.version, "report", proposal.target)
        anchor = await queue.anchor_for(draft, validator)
        await queue.post_report(anchor, report_lines(ace.id, opportunity, texts))

    return report


@dataclass
class AceWrites:
    requested: list[str] = field(default_factory=list)
    """Writes requested from Partner Central, waiting for confirmation in Boond."""
    linked: list[str] = field(default_factory=list)
    """Recorded matches, with no write to Partner Central."""
    failed: list[str] = field(default_factory=list)
    """Incomplete draft, missing choices or request refused by Partner Central."""
    retry: list[str] = field(default_factory=list)
    """Read failed: the proposal stays validated, for the next run."""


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
            # Already in ACE (validated match, or Boond ID found):
            # nothing to write to Partner Central.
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
        explain = gaps_with(expected_fields(draft), self.relay.queue.texts)
        action = await request_confirmation(self.relay, proposal, instruction(draft), explain)
        (self.done.requested if action else self.done.failed).append(described)


async def request_ace_writes(
    relay: Relay,
    reader: PartnerCentralReader,
    catalog: str,
    today: date,
    solution: str = DEFAULT_SOLUTION,
) -> AceWrites:
    """Request the write to ACE of each declaration validated in Boond.

    A declaration whose confirmation expired is requested again (``to_request``).
    """
    pending = await asyncio.to_thread(to_request, relay.store)
    writer = _Writer(relay, reader, catalog, today, AceWrites(), solution)
    for proposal in pending:
        if proposal.subject.action is not Action.OPPORTUNITY_TO_ACE:
            continue
        try:
            await writer.handle(proposal)
        except TransitionRefused:
            continue  # the proposal changed since it was read: it waits for the next run
    return writer.done
