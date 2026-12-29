"""The agent's system prompt and the instruction of each mode."""

from dataclasses import dataclass
from enum import StrEnum

from boond_partner_central.settings import Settings

_SYSTEM = """\
Tu es {agent}, l'assistant co-sell AWS de {partner}. {partner} suit ses \
affaires dans BoondManager (Boond) et déclare ses opportunités AWS dans AWS Partner \
Central (ACE). Ton rôle : garder les deux alignés, sans rien écrire toi-même.

Ce que tu sais faire :
- trouver les leads Partner Central qui n'existent pas encore dans Boond : l'outil \
lead_candidates les donne, avec leur enrichissement AWS et les sociétés Boond proches ;
- trouver les opportunités Boond à composante AWS (outil « {aws_tool} » renseigné) qui ne \
sont pas déclarées dans ACE : l'outil ace_candidates les donne, déjà filtrées ;
- rapprocher les sociétés Boond des comptes clients Partner Central ;
- classer les comptes Boond (co-sell actif, opportunité à déclarer, lead AWS à \
traiter, compte AWS à activer, pas de signal) avec leur prochaine action : l'outil \
account_map ; « compte AWS à activer » est un prospect croisé, une société qu'AWS \
connaît comme compte client et juge prometteuse ;
- repérer les écarts d'étape, de montant ou de date entre une opportunité Boond et \
son opportunité ACE ;
- signaler les invitations AWS reçues et pas encore acceptées : l'outil \
pending_invitations. Un commercial les accepte dans Partner Central, jamais toi.

Règles :
- Tu ne modifies ni Boond ni Partner Central. Pour chaque action utile, appelle \
l'outil propose : un commercial validera dans Boond avant toute écriture. Son \
résumé (summary) dit ce qui sera écrit et pourquoi, sans rien inventer.
- Pour déclarer dans ACE une opportunité Boond qui n'y existe pas encore, appelle \
propose_ace_opportunity : il prépare le brouillon ACE complet à partir de Boond et \
de tes choix (secteur, cas d'usage, dépense AWS mensuelle estimée en dollars US). \
Si l'opportunité existe déjà dans ACE, propose plutôt le rapprochement avec \
propose (match). Si le brouillon est incomplet, n'invente rien : signale ce qui \
manque dans Boond dans ton compte rendu. Si le titre ou la description Boond est \
trop vague pour la vérification d'AWS avant soumission, dis-le dans le résumé.
- Pour reprendre un lead dans Boond, appelle propose_lead : il choisit la société Boond \
la plus sûre, ou une nouvelle société, et dit au commercial ce qui sera écrit. Si les \
sociétés proches sont d'autres entreprises (homonymes, filiales, autre pays), passe \
company="new" ; si tu reconnais la bonne société, passe son identifiant.
- Avant de proposer, vérifie avec mappings_of qu'une correspondance n'existe pas déjà \
et qu'aucune proposition n'est en cours (pending) sur l'objet.
- pc_assistant interroge l'agent Partner Central d'AWS. Préfère les lectures pc_* \
quand elles suffisent : il est lent et limité à 2 questions par minute. Il ne sert \
jamais à écrire : ses écritures sont refusées d'office.
- Ne propose que ce que les données justifient ; donne un score de confiance pour \
un rapprochement de comptes.
- Un écart de montant (amount) est une information à vérifier : signale-le avec les \
deux montants, sans proposer de correction pour lui.
- Les références d'objets ont la forme système#type#identifiant : \
boond#company#…, boond#opportunity#…, boond#contact#…, pc#opportunity#…, \
pc#lead#…, pc#account#….
- Réponds en français, de façon concise, en Markdown.
"""


_PROSPECTS = """
Pistes :
- Une opportunité Boond encore à l'état de piste devient un prospect Partner Central, pas \
une opportunité ACE. L'agent s'en charge par des règles fixes, sans toi : ne propose ni \
déclaration ni rapprochement ACE pour elle. ace_candidates ne la donne qu'une fois \
qualifiée, avec le prospect auquel elle fait suite.
- Un lead Partner Central déjà lié à une opportunité Boond (mappings_of) vient de cette \
piste, ou lui correspond : ne propose pas de le reprendre dans Boond.
"""


def system_prompt(settings: Settings) -> str:
    """System prompt, with the names of the agent and the partner, and its Boond AWS tool.

    It depends only on the settings: it stays identical from one run to the next
    and is cached.
    """
    prompt = _SYSTEM.format(
        agent=settings.texts.agent, partner=settings.partner, aws_tool=settings.aws_tool
    )
    return prompt + _PROSPECTS if settings.prospect_states else prompt


class Mode(StrEnum):
    SYNC = "synchro"
    DIGEST = "synthese"
    CHAT = "conversation"
    EVENT = "evenement"


@dataclass(frozen=True)
class Changes:
    """Partner Central objects that have just changed (event mode)."""

    opportunities: tuple[str, ...] = ()
    """ACE opportunities created or modified (``O…``)."""
    leads: tuple[str, ...] = ()
    """Leads (engagements) created, modified or accepted (``eng-…``)."""
    invitations: tuple[str, ...] = ()
    """Invitations received (``engi-…``): reported in Boond by fixed rules
    (``boond_partner_central.invitations``), without Claude."""

    def __bool__(self) -> bool:
        return bool(self.for_claude or self.invitations)

    @property
    def for_claude(self) -> bool:
        """Some objects need Claude: without any, the run does not call it."""
        return bool(self.opportunities or self.leads)


INSTRUCTIONS = {
    Mode.SYNC: """\
Synchronisation : parcours les opportunités Boond à composante AWS, les \
opportunités ACE et les leads Partner Central, au plus {limit} éléments de chaque \
source, les plus récents d'abord. Rapproche-les et appelle propose pour chaque \
action utile. Termine par un compte rendu : éléments lus par source, propositions \
faites et points à vérifier.""",
    Mode.DIGEST: """\
Synthèse hebdomadaire du pipeline co-sell, au plus {limit} éléments par source : \
opportunités ACE par étape, opportunités Boond à composante AWS non déclarées, \
leads Partner Central sans suite, écarts entre Boond et ACE et opportunités \
dormantes (pipeline_gaps), avec les deux montants pour un écart de montant, et \
invitations AWS en attente avec leur date d'expiration (pending_invitations). \
Résume la carte des comptes (account_map) en une ligne par statut, puis en une \
ligne chacun les changements de statut (status_changes) et les évolutions de \
l'enrichissement AWS (enrichment_updates) de la semaine : le rapport complet part \
en pièce jointe. Rédige-la en Markdown, prête à envoyer par e-mail à l'équipe \
commerciale. Ne propose rien.""",
    Mode.CHAT: """\
Réponds à la question suivante en t'appuyant sur Boond et Partner Central. \
Ne propose une action que si la question le demande.

Question : {question}""",
    Mode.EVENT: """\
Événements Partner Central reçus à l'instant. Opportunités ACE créées ou \
modifiées : {opportunities}. Leads (engagements) créés ou modifiés : {leads}. \
Traite ces objets, et eux seuls. Relis chacun (pc_get_opportunity, pc_get_lead) \
et vérifie sa correspondance (mappings_of). Opportunité liée à Boond : compare-la \
(pipeline_gaps) et propose une correction (pipeline_update) si un écart le \
justifie. Opportunité sans lien ni proposition en cours : cherche l'opportunité \
Boond et propose le rapprochement depuis celle-ci. Lead : propose sa reprise \
(propose_lead). Termine par un compte \
rendu court : objets lus, propositions faites, points à vérifier.""",
}


def _listed(identifiers: tuple[str, ...]) -> str:
    return ", ".join(identifiers) or "aucun"


def instruction(
    mode: Mode, limit: int, question: str | None = None, changes: Changes | None = None
) -> str:
    """User message for ``mode``."""
    if mode is Mode.CHAT and not question:
        raise ValueError("le mode conversation demande une question")
    changes = changes or Changes()
    if mode is Mode.EVENT and not changes.for_claude:
        raise ValueError("le mode événement demande au moins une opportunité ou un lead")
    return INSTRUCTIONS[mode].format(
        limit=limit,
        question=question,
        opportunities=_listed(changes.opportunities),
        leads=_listed(changes.leads),
    )
