"""Validation actions in Boond, through the Gateway.

Each proposal from the agent becomes a Boond "Note" action that carries the "ACE à valider"
flag. The salesperson decides on that action, in Boond or from Claude Desktop: they replace
the flag with "ACE validé" or "ACE refusé", and write the reason for a refusal in the action,
where it stays in Boond.

The action is attached to the Boond opportunity or contact concerned, otherwise to a contact
of the Boond company concerned (Boond does not attach an action to a company alone),
otherwise to the record of the resource that validates for this deployment: a new lead has
no record in Boond yet.

Decisions are read with two action searches filtered by flag. The text of a proposal only
goes to Boond, never to the table.

Everything goes through the Boond Gateway (``boond_partner_central.agent.boond_gateway``),
with tools that Claude does not see: its own Boond tools are read-only.
"""

import html
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final, Protocol

from mcp.types import CallToolResult

from boond_partner_central.mappings import Action, Ref, Subject, System, boond

TOOL_PREFIX: Final = "boond___"
PENDING_FLAG: Final = "ACE à valider"
VALIDATED_FLAG: Final = "ACE validé"
REFUSED_FLAG: Final = "ACE refusé"
TO_CONFIRM_FLAG: Final = "ACE à confirmer"
CONFIRMED_FLAG: Final = "ACE confirmé"
FLAG_NAMES: Final = (PENDING_FLAG, VALIDATED_FLAG, REFUSED_FLAG, TO_CONFIRM_FLAG, CONFIRMED_FLAG)
"""Flags of both validations, in ``ReviewFlags`` order."""
NOTE_TYPE: Final = "Note"
PAGE_SIZE: Final = 100
MAX_SUMMARY: Final = 4000
MAX_WRITES: Final = 8000
"""Maximum size of what Partner Central will write, copied into the action for confirmation."""

ANCHORS: Final = {"opportunity": "opportunityId", "contact": "contactId", "resource": "resourceId"}
"""Boond objects a validation action can be attached to, with their parameter."""

TITLES: Final = {
    Action.LEAD_TO_BOOND: "Créer dans Boond un lead AWS",
    Action.OPPORTUNITY_TO_ACE: "Déclarer l'opportunité dans ACE",
    Action.ACCOUNT_MAPPING: "Rapprocher le compte de Partner Central",
    Action.PIPELINE_UPDATE: "Mettre à jour l'opportunité ACE",
    Action.ACCOUNT_TO_PC: "Déclarer des comptes clients dans Partner Central",
}
MATCH_TITLES: Final = {
    Action.OPPORTUNITY_TO_ACE: "Rapprocher l'opportunité de son opportunité ACE",
}
"""Title of a proposal that matches the object with an existing object (``target``)."""

INSTRUCTIONS: Final = (
    f"Pour décider, remplacez le flag « {PENDING_FLAG} » de cette action par "
    f"« {VALIDATED_FLAG} » ou « {REFUSED_FLAG} ». En cas de refus, écrivez le motif "
    "dans cette action. Rien n'est écrit dans Partner Central sans votre validation, "
    "et Partner Central demande encore votre confirmation avant d'écrire."
)

CONFIRM_INSTRUCTIONS: Final = (
    f"Pour confirmer, remplacez le flag « {TO_CONFIRM_FLAG} » de cette action par "
    f"« {CONFIRMED_FLAG} » : Partner Central écrira exactement ce qui précède. Sinon, "
    f"posez « {REFUSED_FLAG} » et écrivez le motif dans cette action. La demande de "
    "Partner Central expire au bout de 47 heures : une réponse plus tardive n'est pas "
    "transmise, et la demande est refaite dans une nouvelle action."
)

_FLAG_LINE = re.compile(r"\[flag #(\d+)\] \| ([^|\n]+)")
_ACTION_LINE = re.compile(r"\[action #(\d+)\]")
# The tabs of a record return a JSON array of records.
_CONTACT_RECORD = re.compile(r'"id"\s*:\s*"(\d+)"\s*,\s*"type"\s*:\s*"contact"')
_CREATED_ID = re.compile(r"\bID: (\d+)")
_TOTAL = re.compile(r"Total: (\d+)")


class ReviewError(RuntimeError):
    """The Boond Gateway refused a call, or Boond is not set up for validation."""


class ToolCaller(Protocol):
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> CallToolResult: ...


class Verdict(StrEnum):
    VALIDATED = "validated"
    REFUSED = "refused"
    PENDING = "pending"


@dataclass(frozen=True)
class ReviewFlags:
    pending: int
    validated: int
    refused: int
    to_confirm: int
    confirmed: int


def _text(result: CallToolResult) -> str:
    return "".join(getattr(block, "text", "") for block in result.content)


def note_text(subject: Subject, version: str, summary: str, target: Ref | None = None) -> str:
    """Return the action's HTML text: the object, Claude's proposal, then the instructions.

    Boond titles the action with the name of the record it is attached to: the first line of
    the text is what says which proposal it is.
    """
    title = (MATCH_TITLES if target else TITLES).get(subject.action, TITLES[subject.action])
    lines = [
        f"Co-sell AWS · {title} · à valider",
        "Proposition de l'agent Boond Co-sell Copilot.",
        f"Objet : {subject.source.key} (version {version}).",
        *([f"Rapproché de : {target.key}."] if target else []),
        "",
        *summary.strip().splitlines(),
        "",
        INSTRUCTIONS,
    ]
    return _html(lines)


def confirmation_text(subject: Subject, version: str, writes: list[str]) -> str:
    """Return the confirmation's HTML text: what Partner Central will write, then what to do."""
    lines = [
        f"Co-sell AWS · {TITLES[subject.action]} · à confirmer",
        "Validation n° 2 : Partner Central attend votre confirmation pour écrire.",
        f"Objet : {subject.source.key} (version {version}).",
        "",
        *writes,
        "",
        CONFIRM_INSTRUCTIONS,
    ]
    return _html(lines)


def _html(lines: list[str]) -> str:
    return "<br>".join(html.escape(line, quote=False) for line in lines)


@dataclass(frozen=True)
class Draft:
    """Claude's proposal: the table keeps its references, Boond its summary."""

    subject: Subject
    version: str
    summary: str
    target: Ref | None = None
    score: float | None = None
    ace: Mapping[str, Any] | None = None
    """Claude's choices for an ACE draft (``boond_partner_central.ace_draft``)."""


@dataclass(frozen=True)
class Anchor:
    """Boond record to post the action on, and a company to also attach it to."""

    record: Ref
    company: Ref | None = None


@dataclass
class BoondReviewQueue:
    """Validation actions in Boond, through the Gateway."""

    client: ToolCaller
    _flags: ReviewFlags | None = field(default=None, init=False)
    _note_types: dict[str, int] = field(default_factory=dict, init=False)

    async def _call(self, tool: str, arguments: dict[str, Any]) -> CallToolResult:
        result = await self.client.call_tool(TOOL_PREFIX + tool, arguments)
        if result.is_error:
            first = _text(result).strip().splitlines()[:1] or ["sans message"]
            raise ReviewError(f"{tool} : {first[0][:300]}")
        return result

    async def flags(self) -> ReviewFlags:
        """Return the flags of both validations, found by name.

        ``examples/create_review_flags.py`` creates them.
        """
        if self._flags is None:
            by_name = await self._flags_by_name()
            missing = [name for name in FLAG_NAMES if name not in by_name]
            if missing:
                raise ReviewError(f"flags absents de Boond : {', '.join(missing)}")
            self._flags = ReviewFlags(*(by_name[name] for name in FLAG_NAMES))
        return self._flags

    async def _flags_by_name(self) -> dict[str, int]:
        result = await self._call("boond_flags_search", {"pageSize": 500})
        return {name.strip(): int(ident) for ident, name in _FLAG_LINE.findall(_text(result))}

    async def create_missing_flags(self) -> list[str]:
        """Create the missing validation flags in Boond; return their names."""
        existing = await self._flags_by_name()
        created = [name for name in FLAG_NAMES if name not in existing]
        for name in created:
            await self._call("boond_flags_create", {"name": name})
        self._flags = None
        return created

    async def note_type(self, kind: str) -> int:
        """Return the ID of the "Note" action type for an action attached to a ``kind``."""
        if kind not in self._note_types:
            result = await self._call(
                "boond_application_dictionary", {"dictionaryType": f"setting.action.{kind}"}
            )
            text = _text(result)
            found = re.search(r'"id"\s*:\s*(\d+)[^{}]*"value"\s*:\s*"' + NOTE_TYPE + '"', text)
            if found is None:
                raise ReviewError(f"type d'action « {NOTE_TYPE} » absent pour {kind}")
            self._note_types[kind] = int(found.group(1))
        return self._note_types[kind]

    async def contact_of(self, company: Ref) -> Ref | None:
        """Return a contact of the company to attach the action to, if there is one."""
        result = await self._call("boond_companies_contacts", {"id": company.id})
        found = _CONTACT_RECORD.search(_text(result))
        return boond("contact", found.group(1)) if found else None

    async def anchor_for(self, draft: Draft, validator: Ref | None) -> Anchor:
        """Return where to post the validation action of ``draft``.

        The Boond opportunity or contact of the source or target, otherwise a contact of their
        Boond company, otherwise the resource that validates for this deployment.
        """
        refs = [r for r in (draft.subject.source, draft.target) if r and r.system is System.BOOND]
        for ref in refs:
            if ref.kind in ("opportunity", "contact"):
                return Anchor(ref)
        for company in [ref for ref in refs if ref.kind == "company"]:
            contact = await self.contact_of(company)
            if contact is not None:
                return Anchor(contact, company)
        if validator is None:
            raise ReviewError("aucune ressource Boond n'est désignée pour valider ce stage")
        return Anchor(validator)

    async def post(self, draft: Draft, anchor: Anchor) -> Ref:
        """Create the validation action of ``draft``, flagged "ACE à valider"."""
        summary = draft.summary
        if not summary.strip() or len(summary) > MAX_SUMMARY:
            raise ValueError(f"résumé vide ou de plus de {MAX_SUMMARY} caractères")
        flags = await self.flags()
        text = note_text(draft.subject, draft.version, summary, draft.target)
        return await self._create(anchor, text, flags.pending)

    async def post_confirmation(
        self, subject: Subject, version: str, anchor: Anchor, writes: list[str]
    ) -> Ref:
        """Create the action where the salesperson confirms ``writes``.

        The action is flagged "ACE à confirmer".
        """
        if not writes or len("\n".join(writes)) > MAX_WRITES:
            raise ValueError(f"écriture vide ou de plus de {MAX_WRITES} caractères")
        flags = await self.flags()
        text = confirmation_text(subject, version, writes)
        return await self._create(anchor, text, flags.to_confirm)

    async def post_batch(self, anchor: Anchor, lines: list[str], *, confirmation: bool) -> Ref:
        """Create the action where the salesperson decides on a whole batch.

        The action is flagged "ACE à valider", or "ACE à confirmer" for the second validation.
        ``lines`` hold the batch and the instructions.
        """
        if not lines or len("\n".join(lines)) > MAX_WRITES:
            raise ValueError(f"lot vide ou de plus de {MAX_WRITES} caractères")
        flags = await self.flags()
        return await self._create(
            anchor, _html(lines), flags.to_confirm if confirmation else flags.pending
        )

    async def post_report(self, anchor: Anchor, lines: list[str]) -> Ref:
        """Create an information action, without a flag: there is nothing to decide."""
        return await self._create(anchor, _html(lines), None)

    async def _create(self, anchor: Anchor, text: str, flag: int | None) -> Ref:
        where = anchor.record
        arguments: dict[str, Any] = {
            "typeOf": await self.note_type(where.kind),
            ANCHORS[where.kind]: where.id,
            "text": text,
        }
        if anchor.company is not None:
            arguments["companyId"] = anchor.company.id
        created = await self._call("boond_actions_create", arguments)
        ident = (created.structured_content or {}).get("id")
        if ident is None:
            found = _CREATED_ID.search(_text(created))
            if found is None:
                raise ReviewError("boond_actions_create : identifiant de l'action introuvable")
            ident = found.group(1)
        action = boond("action", ident)
        if flag is not None:
            await self._call(
                "boond_flags_attach", {"entity": "action", "id": action.id, "flagId": str(flag)}
            )
        return action

    async def flagged(self, flag: int) -> set[str]:
        """Return the actions that carry ``flag``, across all pages."""
        found: set[str] = set()
        page = 1
        while True:
            result = await self._call(
                "boond_actions_search", {"flags": [flag], "page": page, "pageSize": PAGE_SIZE}
            )
            text = _text(result)
            ids = _ACTION_LINE.findall(text)
            found.update(ids)
            total = _TOTAL.search(text)
            if not ids or total is None or len(found) >= int(total.group(1)):
                return found
            page += 1

    async def verdicts(
        self, actions: Iterable[Ref], *, confirmation: bool = False
    ) -> dict[Ref, Verdict]:
        """Return the decision each action carries: exactly one of the two decision flags.

        Approval is "ACE validé", or "ACE confirmé" for a confirmation; refusal is
        "ACE refusé" in both cases.
        """
        wanted = list(actions)
        if not wanted:
            return {}
        flags = await self.flags()
        validated = await self.flagged(flags.confirmed if confirmation else flags.validated)
        refused = await self.flagged(flags.refused)
        verdicts: dict[Ref, Verdict] = {}
        for action in wanted:
            yes, no = action.id in validated, action.id in refused
            if yes and not no:
                verdicts[action] = Verdict.VALIDATED
            elif no and not yes:
                verdicts[action] = Verdict.REFUSED
            else:
                verdicts[action] = Verdict.PENDING
        return verdicts

    async def close(self, actions: Iterable[Ref], *, confirmation: bool = False) -> None:
        """Remove "ACE à valider" (or "ACE à confirmer") from the actions that still carry it.

        The salesperson usually replaces this flag with their decision, and Boond then refuses
        to remove an absent flag (404). So only the actions that still carry it are touched.
        """
        wanted = {action.id for action in actions}
        if not wanted:
            return
        flags = await self.flags()
        flag = flags.to_confirm if confirmation else flags.pending
        for ident in sorted(wanted & await self.flagged(flag), key=int):
            await self._call(
                "boond_flags_detach", {"entity": "action", "id": ident, "flagId": str(flag)}
            )
