"""The agent's tools written in Python: Partner Central and links.

The Boond tools come from the Gateway (``boond_partner_central.agent.boond_gateway``).
Here: the Partner Central reads on the configured catalog, the questions to the AWS
Partner Central agent (``pc_assistant``), the reading of the existing links, and
``propose``, the agent's only write: a proposal is recorded in the links and proposals
table and put in Boond, where a salesperson approves or rejects it
(``boond_partner_central.review``). In a dry run, it is only noted in
``Proposals.recorded``.

The boto3 calls are synchronous: they go through ``asyncio.to_thread``.
"""

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any, Final, NotRequired, TypedDict

from anthropic import beta_async_tool
from anthropic.lib.tools import BetaAsyncFunctionTool, ToolError
from mcp.shared.exceptions import MCPError

from boond_partner_central.ace_candidates import AWS_TOOL, BoondSearchError, ace_candidates
from boond_partner_central.ace_draft import (
    DEFAULT_SOLUTION,
    DELIVERY_MODELS,
    INDUSTRIES,
    OPPORTUNITY_TYPES,
    PRIMARY_NEEDS,
    SALES_ACTIVITIES,
    USE_CASES,
    AceChoices,
    AceDraft,
    read_facts,
)
from boond_partner_central.agent.partner_central_agent import (
    PartnerCentralAgent,
    PartnerCentralAgentError,
)
from boond_partner_central.boond_records import BoondReadError
from boond_partner_central.mappings import Action, MappingStore, Ref, Subject, System
from boond_partner_central.partner_central_reader import PartnerCentralReader, plain
from boond_partner_central.review import propose_for_review
from boond_partner_central.review_queue import BoondReviewQueue, Draft, ReviewError, ToolCaller
from boond_partner_central.scope import Perimeter

MAX_LIST = 100


def as_json(value: Any) -> str:
    """Compact tool result, with dates in ISO format."""
    return json.dumps(plain(value), ensure_ascii=False, separators=(",", ":"))


def bounded(limit: int) -> int:
    if not 1 <= limit <= MAX_LIST:
        raise ToolError(f"limit doit être compris entre 1 et {MAX_LIST}")
    return limit


def parse_ref(key: str) -> Ref:
    try:
        return Ref.parse(key)
    except ValueError as error:
        raise ToolError(f"référence invalide {key!r} : {error}") from error


def partner_central_tools(reader: PartnerCentralReader) -> list[BetaAsyncFunctionTool[Any]]:
    """Partner Central reads, on the configured catalog."""
    return [*opportunity_tools(reader), *lead_tools(reader)]


def opportunity_tools(reader: PartnerCentralReader) -> list[BetaAsyncFunctionTool[Any]]:
    """ACE opportunities and their AWS-side view."""

    @beta_async_tool
    async def pc_list_opportunities(limit: int = 20, stages: list[str] | None = None) -> str:
        """Liste les opportunités ACE de Partner Central, les plus récemment modifiées d'abord.

        Args:
            limit: nombre maximal d'opportunités, de 1 à 100.
            stages: étapes à garder (Prospect, Qualified, Technical Validation,
                Business Validation, Committed, Launched, Closed Lost) ; toutes si absent.
        """
        found = await asyncio.to_thread(reader.list_opportunities, stages, bounded(limit))
        return as_json(found)

    @beta_async_tool
    async def pc_get_opportunity(identifier: str) -> str:
        """Détail d'une opportunité ACE (client, projet, étape, dates, équipe).

        Args:
            identifier: identifiant de l'opportunité, par exemple O1234567.
        """
        return as_json(await asyncio.to_thread(reader.get_opportunity, identifier))

    @beta_async_tool
    async def pc_get_aws_view(identifier: str) -> str:
        """Vue AWS d'une opportunité ACE : avis d'AWS, engagement, insights, étape côté AWS.

        Args:
            identifier: identifiant de l'opportunité, par exemple O1234567.
        """
        return as_json(await asyncio.to_thread(reader.get_aws_opportunity_summary, identifier))

    return [pc_list_opportunities, pc_get_opportunity, pc_get_aws_view]


def lead_tools(reader: PartnerCentralReader) -> list[BetaAsyncFunctionTool[Any]]:
    """Partner Central leads."""

    @beta_async_tool
    async def pc_list_leads(limit: int = 20) -> str:
        """Liste les leads de Partner Central (engagements de contexte Lead).

        Args:
            limit: nombre maximal de leads, de 1 à 100.
        """
        return as_json(await asyncio.to_thread(reader.list_leads, bounded(limit)))

    @beta_async_tool
    async def pc_get_lead(identifier: str) -> str:
        """Détail d'un lead : client, contact, qualification et contextes.

        Args:
            identifier: identifiant de l'engagement du lead.
        """
        return as_json(await asyncio.to_thread(reader.get_lead, identifier))

    return [pc_list_leads, pc_get_lead]


def assistant_tools(agent: PartnerCentralAgent) -> list[BetaAsyncFunctionTool[Any]]:
    """Questions to the AWS Partner Central agent, on the configured catalog."""

    @beta_async_tool
    async def pc_assistant(question: str) -> str:
        """Pose une question en langage naturel à l'agent Partner Central d'AWS.

        Pour ce que les lectures pc_* ne couvrent pas : analyse du pipeline,
        avis d'AWS sur une opportunité, programmes et financements. Quota de
        2 questions par minute : regroupe tes questions. L'agent AWS garde le
        contexte des questions précédentes du run. Les écritures qu'il voudrait
        faire sont refusées d'office et renvoyées dans refused_writes : pour une
        action utile, appelle propose.

        Args:
            question: question précise, en français ou en anglais.
        """
        try:
            reply = await agent.ask(question)
        except (MCPError, PartnerCentralAgentError) as error:
            raise ToolError(f"agent Partner Central indisponible : {error}") from error
        return as_json(
            {
                "status": reply.status.value,
                "answer": reply.text,
                "tools": reply.tools,
                "refused_writes": [
                    {"tool": write.tool, "parameters": write.parameters} for write in reply.pending
                ],
            }
        )

    return [pc_assistant]


class Match(TypedDict):
    target: str
    score: NotRequired[float]


class AceFields(TypedDict):
    industry: str
    use_case: str
    monthly_aws_spend: int
    delivery_models: NotRequired[list[str]]
    sales_activities: NotRequired[list[str]]
    primary_needs: NotRequired[list[str]]
    opportunity_type: NotRequired[str]


_ALLOWED = {
    "secteur": INDUSTRIES,
    "cas d'usage": USE_CASES,
    "modèle de livraison": DELIVERY_MODELS,
    "activité commerciale": SALES_ACTIVITIES,
    "besoin d'AWS": PRIMARY_NEEDS,
    "type d'opportunité": OPPORTUNITY_TYPES,
}


def _choices(fields: AceFields) -> AceChoices:
    defaults = AceChoices("", "", 0)
    choices = AceChoices(
        industry=fields["industry"],
        use_case=fields["use_case"],
        monthly_aws_spend=fields["monthly_aws_spend"],
        delivery_models=tuple(fields.get("delivery_models", defaults.delivery_models)),
        sales_activities=tuple(fields.get("sales_activities", defaults.sales_activities)),
        primary_needs=tuple(fields.get("primary_needs", defaults.primary_needs)),
        opportunity_type=fields.get("opportunity_type", defaults.opportunity_type),
    )
    problems = choices.problems()
    if problems:
        hints = [
            f"{name} possibles : {', '.join(sorted(allowed))}"
            for name, allowed in _ALLOWED.items()
            if any(problem.startswith(name) for problem in problems)
        ]
        raise ToolError("choix ACE invalides : " + " ; ".join([*problems, *hints]))
    return choices


async def _ace_draft(proposals: "Proposals", source: Ref, fields: AceFields) -> AceDraft:
    """Complete ACE draft of the opportunity, or an error that says what to fix."""
    if source.system is not System.BOOND or source.kind != "opportunity":
        raise ToolError("source attendue : une opportunité Boond (boond#opportunity#…)")
    choices = _choices(fields)
    if proposals.queue is None:
        raise ToolError("Boond indisponible : brouillon ACE impossible")
    try:
        facts = await read_facts(proposals.queue.client, source)
    except (BoondReadError, MCPError) as error:
        raise ToolError(f"lecture Boond impossible : {error}") from error
    if facts.state in proposals.prospect_states:
        raise ToolError(
            "cette opportunité est encore une piste : l'agent en fait un prospect Partner Central, "
            "pas une opportunité ACE. Rien à proposer tant qu'elle n'est pas qualifiée dans Boond"
        )
    draft = AceDraft(facts, choices, proposals.catalog, proposals.solution)
    problems = draft.problems(proposals.today())
    if problems:
        raise ToolError("brouillon ACE incomplet, rien n'est proposé : " + " ; ".join(problems))
    return draft


MATCH_DIRECTIONS: Final = {
    Action.OPPORTUNITY_TO_ACE: (("boond", "opportunity"), ("pc", "opportunity")),
    Action.ACCOUNT_MAPPING: (("boond", "company"), ("pc", "account")),
    Action.PIPELINE_UPDATE: (("boond", "opportunity"), ("pc", "opportunity")),
}
"""Direction of a proposal between two objects: always from Boond, so that a pair has only one
proposal."""


def _check_direction(action: Action, source: Ref, target: Ref) -> None:
    expected = MATCH_DIRECTIONS.get(action)
    found = ((source.system.value, source.kind), (target.system.value, target.kind))
    if expected is not None and found != expected:
        (from_system, from_kind), (to_system, to_kind) = expected
        raise ToolError(
            f"la proposition {action.value} part de Boond : source={from_system}#{from_kind}#…"
            f" (avec sa date de modification Boond), match.target={to_system}#{to_kind}#…"
        )


def _draft(action: str, source: str, version: str, summary: str, match: Match | None) -> Draft:
    try:
        subject = Subject(parse_ref(source), Action(action))
    except ValueError as error:
        raise ToolError(f"action inconnue {action!r}") from error
    target = parse_ref(match["target"]) if match else None
    if target is not None:
        _check_direction(subject.action, subject.source, target)
    elif subject.action is Action.PIPELINE_UPDATE:
        raise ToolError(
            "pipeline_update demande match.target : l'opportunité ACE à corriger (pc#opportunity#…)"
        )
    score = match.get("score") if match else None
    return Draft(subject, version, summary, target, score)


async def _submit(proposals: "Proposals", draft: Draft) -> str:
    if proposals.queue is None:
        raise ToolError("file de validation Boond indisponible")
    try:
        review = await propose_for_review(
            proposals.store, proposals.queue, draft, proposals.validator
        )
    except (ReviewError, ValueError) as error:
        raise ToolError(f"proposition non posée dans Boond : {error}") from error
    if review is None:
        return "Rien de changé : une décision a déjà été prise, ou une version validée attend."
    return f"Proposition en attente de décision sur l'action Boond {review.key}."


@dataclass
class Proposals:
    """Proposals made during a run; in a dry run, nothing is written.

    ``queue`` puts the proposals in Boond; ``validator`` is the Boond resource
    record that receives a validation with no opportunity or contact.
    """

    store: MappingStore
    dry_run: bool
    queue: BoondReviewQueue | None = None
    validator: Ref | None = None
    catalog: str = "Sandbox"
    """Partner Central catalog of the deployment, for the ACE drafts."""
    solution: str = DEFAULT_SOLUTION
    """Partner solution declared in the ACE drafts (``Settings.solution``)."""
    prospect_states: tuple[int, ...] = ()
    """Boond states never declared in ACE (``Settings.prospect_states``); set by the toolbox."""
    perimeter: Perimeter | None = None
    """Records that may receive a proposal (``Settings.scope``); set by the toolbox."""
    today: Callable[[], date] = field(default=lambda: datetime.now(UTC).date())
    recorded: list[dict[str, Any]] = field(default_factory=list)

    async def record(self, draft: Draft) -> str:
        """Note the proposal; outside a dry run, put it in Boond. Out of scope, refuse it."""
        await self._check_scope(draft.subject.source)
        self.recorded.append(
            {
                "action": draft.subject.action.value,
                "source": draft.subject.source.key,
                "version": draft.version,
                "target": draft.target.key if draft.target else None,
                "score": draft.score,
                "summary": draft.summary,
                "ace": dict(draft.ace) if draft.ace else None,
            }
        )
        if self.dry_run:
            return "Proposition notée. Run à blanc : rien n'est enregistré ni posé dans Boond."
        return await _submit(self, draft)

    async def _check_scope(self, source: Ref) -> None:
        if self.perimeter is None:
            return
        try:
            allowed = await self.perimeter.contains(source)
        except (BoondReadError, MCPError) as error:
            raise ToolError(f"périmètre illisible, rien n'est proposé : {error}") from error
        if not allowed:
            raise ToolError(
                f"{source.key} est hors du périmètre réglé pour l'agent : rien n'est proposé, "
                "passe à la suite"
            )


def candidate_tools(
    client: ToolCaller,
    store: MappingStore,
    aws_tool: str = AWS_TOOL,
    perimeter: Perimeter | None = None,
    prospect_states: tuple[int, ...] = (),
) -> list[BetaAsyncFunctionTool[Any]]:
    """Boond opportunities to declare in ACE (read only)."""

    @beta_async_tool(name="ace_candidates")
    async def ace_candidates_tool() -> str:
        """Opportunités Boond à composante AWS (outil « aws ») pas encore déclarées dans ACE.

        Écarte celles déjà liées à une opportunité ACE et celles dont la
        déclaration est déjà validée, écrite ou refusée. pending_version est la
        version d'une déclaration déjà proposée, en attente du commercial : ne la
        repropose que si l'opportunité a changé depuis. prospect est le prospect
        Partner Central auquel elle fait suite, s'il y en a un : cite-le dans ton
        résumé. Une opportunité encore à l'état de piste n'est pas ici quand le
        partenaire en fait des prospects.
        """
        try:
            found = await ace_candidates(client, store, aws_tool, prospect_states)
            if perimeter is not None:
                found = [c for c in found if await perimeter.contains(c.opportunity)]
        except (BoondSearchError, BoondReadError, MCPError) as error:
            raise ToolError(f"recherche Boond impossible : {error}") from error
        return as_json(
            [
                {
                    "source": candidate.opportunity.key,
                    "title": candidate.title,
                    "pending_version": candidate.pending_version,
                    "prospect": candidate.lead.key if candidate.lead else None,
                }
                for candidate in found
            ]
        )

    return [ace_candidates_tool]


def mapping_tools(proposals: Proposals) -> list[BetaAsyncFunctionTool[Any]]:
    """Reading of the links, and proposals to validate."""
    store = proposals.store

    @beta_async_tool
    async def mappings_of(ref: str) -> str:
        """Correspondances d'un objet Boond ou Partner Central : écrites et en cours.

        links : correspondances validées et écrites. pending : propositions qui
        attendent une décision ou une écriture, où l'objet est la source ou la
        cible ; ne les propose pas de nouveau.

        Args:
            ref: référence de l'objet, de la forme système#type#identifiant :
                boond#company#123, boond#opportunity#456, pc#opportunity#O1234567,
                pc#lead#..., pc#account#...
        """
        parsed = parse_ref(ref)
        links, pending = await asyncio.gather(
            asyncio.to_thread(store.links_of, parsed), asyncio.to_thread(store.open_about, parsed)
        )
        return as_json(
            {
                "links": [
                    {
                        "boond": link.boond.key,
                        "pc": link.partner_central.key,
                        "score": link.score,
                        "created_at": link.created_at,
                    }
                    for link in links
                ],
                "pending": [
                    {
                        "action": proposal.action.value,
                        "source": proposal.source.key,
                        "target": proposal.target.key if proposal.target else None,
                        "state": proposal.state.value,
                        "version": proposal.version,
                    }
                    for proposal in pending
                ],
            }
        )

    @beta_async_tool
    async def propose(
        action: str,
        source: str,
        source_version: str,
        summary: str,
        match: Match | None = None,
    ) -> str:
        """Propose une action à faire valider par un commercial dans Boond avant toute écriture.

        Args:
            action: opportunity_to_ace (rapprocher une opportunité Boond d'une
                opportunité ACE existante),
                account_mapping (rapprocher une société Boond d'un compte
                Partner Central) ou pipeline_update (corriger un écart d'étape ou de date).
            source: référence de l'objet de départ, par exemple
                boond#opportunity#456 ou pc#lead#....
            source_version: date de dernière modification de l'objet de départ,
                telle que lue dans Boond ou Partner Central.
            summary: ce que le commercial doit savoir pour décider, en quelques
                lignes : ce qui sera écrit (champs du brouillon ACE, société et
                contact à créer, comptes rapprochés) et pourquoi. Il est posé
                dans Boond seulement.
            match: l'objet visé quand il existe déjà (target) et la confiance
                du rapprochement (score, de 0 à 1). Un rapprochement part
                toujours de Boond : opportunity_to_ace de boond#opportunity#…
                vers pc#opportunity#…, account_mapping de boond#company#… vers
                pc#account#…. Il n'écrit rien dans ACE : le lien est noté dans
                la table et dans Boond seulement. Une correction pipeline_update
                part aussi de Boond : de boond#opportunity#… (avec sa date de
                modification Boond) vers l'opportunité ACE à corriger,
                pc#opportunity#….
        """
        draft = _draft(action, source, source_version, summary, match)
        if draft.subject.action is Action.LEAD_TO_BOOND:
            raise ToolError("lead à écrire dans Boond : appelle propose_lead")
        if draft.subject.action is Action.ACCOUNT_TO_PC:
            raise ToolError(
                "l'envoi des sociétés Boond vers Partner Central se fait par lot, sans toi"
            )
        if draft.subject.action is Action.OPPORTUNITY_TO_LEAD:
            raise ToolError("les pistes Boond deviennent des prospects AWS sans toi")
        if draft.subject.action is Action.OPPORTUNITY_TO_ACE and draft.target is None:
            raise ToolError(
                "déclaration d'une nouvelle opportunité dans ACE : appelle "
                "propose_ace_opportunity ; propose ne sert ici qu'à rapprocher une "
                "opportunité ACE existante (match)"
            )
        return await proposals.record(draft)

    @beta_async_tool
    async def propose_ace_opportunity(
        source: str, source_version: str, summary: str, ace: AceFields
    ) -> str:
        """Propose de déclarer dans ACE une opportunité Boond qui n'y existe pas encore.

        L'outil lit l'opportunité, sa société et son contact dans Boond, y ajoute
        tes choix, et vérifie ce qu'ACE exige. Si un champ manque, rien n'est
        proposé et l'erreur dit quoi corriger : une donnée Boond se corrige dans
        Boond (ne l'invente pas). Le brouillon complet, champ par champ, est posé
        avec ton résumé dans l'action Boond que le commercial validera.

        Le titre et la description viennent tels quels de Boond. Avant de
        soumettre, AWS vérifie que la description dit ce qui bloque chez le
        client et son impact métier, et que le titre nomme le système, l'action
        et la solution AWS. Sinon l'opportunité est créée mais pas soumise, et
        une mise à jour l'empêcherait ensuite d'être soumise : si l'un des deux
        est trop vague, dis dans ton résumé quoi préciser dans Boond avant de
        valider.

        Args:
            source: l'opportunité Boond, par exemple boond#opportunity#456.
            source_version: date de dernière modification de l'opportunité dans Boond.
            summary: pourquoi la déclarer, en quelques lignes, pour le commercial.
            ace: tes choix pour ACE, valeurs exactes des listes d'ACE :
                industry (secteur du client), use_case (cas d'usage, par exemple
                "Migration/Database Migration" ou "Containers & Serverless"),
                monthly_aws_spend (dépense AWS mensuelle estimée du client, en
                dollars US, entier > 0), et au besoin delivery_models (par
                défaut ["Professional Services"]), sales_activities (par défaut
                ["Initialized discussions with customer"]), primary_needs (par
                défaut ["Co-Sell - Technical Consultation"]), opportunity_type
                (par défaut "Net New Business"). Une valeur inconnue renvoie la
                liste des valeurs possibles.
        """
        subject = Subject(parse_ref(source), Action.OPPORTUNITY_TO_ACE)
        draft = await _ace_draft(proposals, subject.source, ace)
        text = "\n".join([summary.strip(), "", *draft.lines()])
        return await proposals.record(
            Draft(subject, source_version, text, ace=draft.choices.as_item())
        )

    return [mappings_of, propose, propose_ace_opportunity]
