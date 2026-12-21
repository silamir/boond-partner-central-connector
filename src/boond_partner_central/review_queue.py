"""Actions de validation dans Boond, par la Gateway (AGT-03).

Chaque proposition de l'agent devient une action Boond « Note » qui porte le
flag « ACE à valider ». Le commercial décide sur cette action, dans Boond ou
depuis Claude Desktop : il remplace le flag par « ACE validé » ou par « ACE
refusé », et écrit dans l'action le motif d'un refus, qui reste dans Boond.

L'action est rattachée à l'opportunité ou au contact Boond concerné, sinon à un
contact de la société Boond concernée (Boond ne rattache pas une action à une
société seule), sinon à la fiche de la ressource qui valide pour le stage : un
nouveau lead n'a pas encore de fiche dans Boond.

Les décisions sont lues par deux recherches d'actions filtrées par flag. Le
texte de la proposition ne va que dans Boond, jamais dans la table.

Tout passe par la Gateway Boond (``boond_partner_central.agent.boond_gateway``), avec des
outils que Claude ne voit pas : ses outils Boond sont en lecture seule.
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
"""Flags des deux validations, dans l'ordre de ``ReviewFlags``."""
NOTE_TYPE: Final = "Note"
PAGE_SIZE: Final = 100
MAX_SUMMARY: Final = 4000
MAX_WRITES: Final = 8000
"""Taille maximale de ce que Partner Central va écrire, recopié pour confirmation."""

ANCHORS: Final = {"opportunity": "opportunityId", "contact": "contactId", "resource": "resourceId"}
"""Objets Boond où une action de validation peut être rattachée, et leur paramètre."""

TITLES: Final = {
    Action.LEAD_TO_BOOND: "Créer dans Boond un lead AWS",
    Action.OPPORTUNITY_TO_ACE: "Déclarer l'opportunité dans ACE",
    Action.ACCOUNT_MAPPING: "Rapprocher le compte de Partner Central",
    Action.PIPELINE_UPDATE: "Mettre à jour l'opportunité ACE",
}
MATCH_TITLES: Final = {
    Action.OPPORTUNITY_TO_ACE: "Rapprocher l'opportunité de son opportunité ACE",
}
"""Titre d'une proposition qui rapproche l'objet d'un objet existant (``target``)."""

INSTRUCTIONS: Final = (
    f"Pour décider, remplacez le flag « {PENDING_FLAG} » de cette action par "
    f"« {VALIDATED_FLAG} » ou « {REFUSED_FLAG} ». En cas de refus, écrivez le motif "
    "dans cette action. Rien n'est écrit dans Partner Central sans votre validation, "
    "et Partner Central demande encore votre confirmation avant d'écrire."
)

CONFIRM_INSTRUCTIONS: Final = (
    f"Pour confirmer, remplacez le flag « {TO_CONFIRM_FLAG} » de cette action par "
    f"« {CONFIRMED_FLAG} » : Partner Central écrira exactement ce qui précède. Sinon, "
    f"posez « {REFUSED_FLAG} » et écrivez le motif dans cette action. Sans réponse "
    "sous 48 heures, la demande de Partner Central expire."
)

_FLAG_LINE = re.compile(r"\[flag #(\d+)\] \| ([^|\n]+)")
_ACTION_LINE = re.compile(r"\[action #(\d+)\]")
# Les onglets d'une fiche renvoient un tableau JSON d'enregistrements.
_CONTACT_RECORD = re.compile(r'"id"\s*:\s*"(\d+)"\s*,\s*"type"\s*:\s*"contact"')
_CREATED_ID = re.compile(r"\bID: (\d+)")
_TOTAL = re.compile(r"Total: (\d+)")


class ReviewError(RuntimeError):
    """La Gateway Boond a refusé un appel, ou Boond n'est pas configuré pour valider."""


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
    """Texte HTML de l'action : l'objet, la proposition de Claude, puis le mode d'emploi.

    Boond donne à l'action le nom de sa fiche comme titre : c'est la première
    ligne du texte qui dit de quelle proposition il s'agit.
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
    """Texte HTML de la confirmation : ce que Partner Central va écrire, puis le geste."""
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
    """Proposition de Claude : la table en garde les références, Boond le résumé."""

    subject: Subject
    version: str
    summary: str
    target: Ref | None = None
    score: float | None = None
    ace: Mapping[str, Any] | None = None
    """Choix de Claude pour un brouillon ACE (``boond_partner_central.ace_draft``)."""


@dataclass(frozen=True)
class Anchor:
    """Fiche Boond où poser l'action, et la société à laquelle la rattacher aussi."""

    record: Ref
    company: Ref | None = None


@dataclass
class BoondReviewQueue:
    """Actions de validation dans Boond, par la Gateway."""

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
        """Les flags des deux validations, par leur nom ; ``scripts/review_flags.py`` les crée."""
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
        """Crée dans Boond les flags des validations qui manquent ; renvoie leurs noms."""
        existing = await self._flags_by_name()
        created = [name for name in FLAG_NAMES if name not in existing]
        for name in created:
            await self._call("boond_flags_create", {"name": name})
        self._flags = None
        return created

    async def note_type(self, kind: str) -> int:
        """Identifiant du type d'action « Note » pour une action rattachée à ``kind``."""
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
        """Un contact de la société, pour y rattacher l'action, s'il y en a un."""
        result = await self._call("boond_companies_contacts", {"id": company.id})
        found = _CONTACT_RECORD.search(_text(result))
        return boond("contact", found.group(1)) if found else None

    async def anchor_for(self, draft: Draft, validator: Ref | None) -> Anchor:
        """Où poser l'action de validation de ``draft``.

        L'opportunité ou le contact Boond de la source ou de la cible, sinon un
        contact de leur société Boond, sinon la ressource qui valide pour le stage.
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
        """Crée l'action de validation de ``draft`` et y pose « ACE à valider »."""
        summary = draft.summary
        if not summary.strip() or len(summary) > MAX_SUMMARY:
            raise ValueError(f"résumé vide ou de plus de {MAX_SUMMARY} caractères")
        flags = await self.flags()
        text = note_text(draft.subject, draft.version, summary, draft.target)
        return await self._create(anchor, text, flags.pending)

    async def post_confirmation(
        self, subject: Subject, version: str, anchor: Anchor, writes: list[str]
    ) -> Ref:
        """Crée l'action où le commercial confirme ``writes`` et y pose « ACE à confirmer »."""
        if not writes or len("\n".join(writes)) > MAX_WRITES:
            raise ValueError(f"écriture vide ou de plus de {MAX_WRITES} caractères")
        flags = await self.flags()
        text = confirmation_text(subject, version, writes)
        return await self._create(anchor, text, flags.to_confirm)

    async def post_report(self, anchor: Anchor, lines: list[str]) -> Ref:
        """Crée une action d'information, sans flag : il n'y a rien à décider."""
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
        """Actions qui portent ``flag``, toutes pages."""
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
        """Décision portée par chaque action : un seul des deux flags de décision.

        L'accord est « ACE validé », ou « ACE confirmé » pour une confirmation ;
        le refus est « ACE refusé » dans les deux cas.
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
        """Retire « ACE à valider » (ou « ACE à confirmer ») des actions qui le portent encore.

        Le commercial remplace d'habitude ce flag par sa décision : Boond refuse
        alors de retirer un flag absent (404). Seules les actions qui le portent
        encore sont donc touchées.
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
