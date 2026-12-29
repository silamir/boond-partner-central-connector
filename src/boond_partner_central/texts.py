"""Texts the connector writes in Boond, and the names it looks for there.

``Settings.texts`` holds them. Every default is the French text of the example agent: a
partner replaces only what differs, with ``Texts(agent="…", decide="…")``.

A text is a ``str.format`` template. Each one may use ``{agent}`` and the flag names
(``{pending}``, ``{validated}``, ``{refused}``, ``{to_confirm}``, ``{confirmed}``), plus the
fields of its default value. An unknown field is refused when the settings are built, not
in the middle of a run.

Not here, and in French: Claude's prompt, the account map report, and the description of an
AWS enrichment or of a company match.
"""

from dataclasses import dataclass, fields
from string import Formatter
from typing import Final

from boond_partner_central.mappings import Action


@dataclass(frozen=True)
class FlagNames:
    """Boond flags of both validations, found by name in Boond."""

    pending: str = "ACE à valider"
    validated: str = "ACE validé"
    refused: str = "ACE refusé"
    to_confirm: str = "ACE à confirmer"
    confirmed: str = "ACE confirmé"

    def __post_init__(self) -> None:
        if len(set(self.names)) < len(self.names):
            raise ValueError("flag names must all be different")
        for name in self.names:
            if not name or name != name.strip() or "|" in name or "\n" in name:
                raise ValueError(f"flag name that cannot be found in Boond: {name!r}")

    @property
    def names(self) -> tuple[str, ...]:
        """The five names, in the order of the fields."""
        return tuple(getattr(self, field.name) for field in fields(self))


@dataclass(frozen=True)
class Texts:
    agent: str = "Boond Co-sell Copilot"
    """Name of the agent, in Boond, in Claude's prompt and for the AWS agent."""
    flags: FlagNames = FlagNames()
    note_type: str = "Note"
    """Boond action type of every action (``setting.action.*`` dictionaries)."""

    # First validation (``review_queue``, ``account_batches``).
    title_lead: str = "Créer dans Boond un lead AWS"
    title_declare: str = "Déclarer l'opportunité dans ACE"
    title_match: str = "Rapprocher l'opportunité de son opportunité ACE"
    title_account: str = "Rapprocher le compte de Partner Central"
    title_pipeline: str = "Mettre à jour l'opportunité ACE"
    title_prospect: str = "Rapprocher la piste d'un prospect AWS"
    title_batch: str = "Déclarer des comptes clients dans Partner Central"
    proposal_heading: str = "Co-sell AWS · {title} · à valider"
    proposal_from: str = "Proposition de l'agent {agent}."
    subject: str = "Objet : {subject} (version {version})."
    matched_with: str = "Rapproché de : {target}."
    decide: str = (
        "Pour décider, remplacez le flag « {pending} » de cette action par "
        "« {validated} » ou « {refused} ». En cas de refus, écrivez le motif "
        "dans cette action. Rien n'est écrit dans Partner Central sans votre validation, "
        "et Partner Central demande encore votre confirmation avant d'écrire."
    )
    batch_from: str = (
        "Proposition de l'agent {agent} : {count} sociétés Boond à déclarer comme comptes "
        "clients Partner Central (catalog {catalog}). AWS les rapprochera de ses clients et "
        "les enrichira : programmes, scores, plan de compte."
    )
    batch_company: str = "- Société Boond {company} · {name} · {website} · {country}"
    no_website: str = "sans site web"
    no_country: str = "pays inconnu"
    batch_decide: str = (
        "Pour décider, remplacez le flag « {pending} » de cette action par "
        "« {validated} » ou « {refused} » : la décision vaut pour tout le lot. "
        "Un lot refusé n'est pas reproposé. Rien n'est écrit dans Partner Central sans "
        "votre validation, puis votre confirmation de la liste exacte des comptes."
    )

    # Second validation (``review_queue``, ``confirmation``, ``fields``, ``account_push``).
    confirmation_heading: str = "Co-sell AWS · {title} · à confirmer"
    confirmation_from: str = (
        "Validation n° 2 : Partner Central attend votre confirmation pour écrire."
    )
    confirm: str = (
        "Pour confirmer, remplacez le flag « {to_confirm} » de cette action par "
        "« {confirmed} » : Partner Central écrira exactement ce qui précède. Sinon, "
        "posez « {refused} » et écrivez le motif dans cette action. La demande de "
        "Partner Central expire au bout de 47 heures : une réponse plus tardive n'est pas "
        "transmise, et la demande est refaite dans une nouvelle action."
    )
    write: str = "Écriture Partner Central : {tool}"
    no_gap: str = "Aucun écart avec le brouillon validé (validation n° 1)."
    gaps: str = "Écarts avec le brouillon validé (validation n° 1) :"
    gap_removed: str = "- retiré : {path} ({value})"
    gap_changed: str = "- modifié : {path} : {value} → {written}"
    gap_added: str = "- ajouté : {path} : {value}"
    changes: str = "Changements dans l'opportunité ACE {opportunity} :"
    change: str = "- {path} : {before} → {value}"
    change_not_as_asked: str = "- attention : {path} demandé « {wanted} », préparé « {prepared} »"
    no_change: str = "- aucun"
    empty: str = "(vide)"
    absent: str = "(absent)"
    batch_confirmation: str = (
        "Validation n° 2 : voici exactement les {count} comptes clients qui seront créés dans "
        "Partner Central."
    )
    batch_confirm: str = (
        "Pour confirmer, remplacez le flag « {to_confirm} » de cette action par "
        "« {confirmed} » : l'agent créera exactement ces comptes. Sinon, posez "
        "« {refused} » et écrivez le motif dans cette action."
    )

    # Reports of what was written (``ace_write``, ``pipeline_write``, ``account_push``).
    ace_heading: str = "Co-sell AWS · opportunité ACE {opportunity}"
    ace_linked: str = (
        "Opportunité Boond {source} liée à l'opportunité ACE {opportunity} (catalog "
        "{catalog}, identifiant partenaire {identifier})."
    )
    ace_created: str = "Créée par l'agent {agent} après double validation."
    ace_matched: str = "Rapprochée d'une opportunité ACE existante après validation."
    ace_review: str = "Statut de revue AWS : {review}."
    pipeline_heading: str = "Co-sell AWS · correction de pipeline · opportunité ACE {opportunity}"
    pipeline_done: str = (
        "Correction validée dans Boond : l'agent {agent} a écrit dans ACE ce que "
        "vous avez confirmé, ou rien si ACE était déjà à jour."
    )
    pipeline_state: str = (
        "Dans ACE : étape {stage} · date de clôture visée {close} · statut de revue AWS {review}."
    )
    unknown_status: str = "inconnu"
    unknown_value: str = "inconnue"
    unreadable: str = "illisible"
    not_updated: str = "Co-sell AWS · opportunité ACE {opportunity} non mise à jour"
    blocked_closed_lost: str = (
        "ACE demande un motif de perte, que Boond ne donne pas : fermez l'opportunité ACE "
        "vous-même dans Partner Central, avec son motif."
    )
    blocked_close_date: str = (
        "La date de clôture de l'opportunité Boond est passée, et ACE la refuse : mettez-la "
        "à jour dans Boond, l'agent proposera une nouvelle correction."
    )
    not_prepared: str = (
        "Partner Central n'a pas préparé cette mise à jour telle que vous l'avez validée : rien "
        "n'a été écrit. Faites la correction vous-même dans Partner Central."
    )
    batch_report_heading: str = "Co-sell AWS · {title} · résultat"
    batch_report: str = (
        "Comptes clients créés dans Partner Central (catalog {catalog}) après vos deux "
        "validations. AWS les rapproche de ses clients ; leur enrichissement arrivera en "
        "note datée sur chaque société."
    )
    batch_created: str = "- Société Boond {company} → compte client {account}"
    batch_changed: str = "- Société Boond {company} : modifiée dans Boond, non envoyée."
    batch_failed: str = "- Société Boond {company} : refusée par Partner Central ({code})."

    # Automatic customer accounts (``account_sync``).
    sync_heading: str = "Co-sell AWS · mappage des comptes clients · compte rendu"
    sync_report: str = (
        "L'agent {agent} a aligné les comptes clients de Partner Central (catalog {catalog}) "
        "sur les clients Boond."
    )
    sync_counts: str = (
        "Comptes créés : {created} · mis à jour : {updated} · refusés : {rejected} · restant à "
        "créer : {waiting} · à vérifier : {issues}."
    )
    sync_updated: str = "- Société Boond {company} : {fields} mis à jour dans {account}"
    sync_more: str = "- et {count} autres"
    sync_footer: str = (
        "Compte rendu sans décision à prendre. Les comptes à vérifier sont listés dans la "
        "carte des comptes."
    )

    # Leads (``lead_boond``).
    lead_plan: str = "À écrire dans Boond après validation :"
    lead_new_company: str = "- Société : créer « {company} »{where} ; aucune société Boond proche."
    lead_sure_company: str = (
        "- Société : rattacher le lead à la société Boond {id} « {company} » "
        "(rapprochement sûr, {score})."
    )
    lead_unsure_company: str = (
        "- Société : rattacher le lead à la société Boond {id} « {company} » "
        "(RAPPROCHEMENT À CONFIRMER, {score}). Valide seulement si c'est bien la même "
        "société ; sinon, refuse."
    )
    lead_contact: str = (
        "- Contact : reprendre {contact} s'il existe déjà dans la société, sinon le créer{details}."
    )
    lead_no_contact: str = (
        "- Contact : aucun nom complet dans le lead ; la note ira sur la fiche du validateur."
    )
    lead_note: str = "- Note : l'enrichissement AWS et la motion recommandée ci-dessous."
    lead_company_note: str = (
        "Créée par {agent} depuis le lead Partner Central {lead}, après validation dans Boond."
    )
    lead_heading: str = "Co-sell AWS · lead Partner Central {lead}"
    lead_linked: str = "Lead AWS rattaché à la société Boond {company} après validation."

    # Prospects from Boond leads (``prospect_sync``, ``prospect_tracking``).
    prospect_decide: str = (
        "Pour décider, remplacez le flag « {pending} » de cette action par « {validated} » si "
        "c'est le même prospect, ou par « {refused} » si c'en est un autre. Rien n'est écrit "
        "dans Partner Central par cette décision."
    )
    prospect_ask: str = (
        "AWS connaît déjà un prospect proche de cette piste : {lead} ({reasons}).\n"
        "RAPPROCHEMENT À CONFIRMER : est-ce le même ? L'agent ne crée pas de prospect tant que "
        "vous n'avez pas répondu."
    )
    prospect_heading: str = "Co-sell AWS · prospect Partner Central {lead}"
    prospect_linked: str = (
        "La piste Boond {opportunity} correspond à un prospect qu'AWS connaît déjà ({reasons}) : "
        "l'agent {agent} l'a reliée, sans rien écrire dans Partner Central."
    )
    prospect_confirmed: str = (
        "La piste Boond {opportunity} est reliée à ce prospect après votre validation."
    )
    prospect_created: str = (
        "L'agent {agent} a créé ce prospect dans Partner Central (catalog {catalog}). Voici "
        "exactement ce qui a été envoyé à AWS :"
    )
    prospect_next: str = (
        "AWS va l'enrichir : l'agent notera ici ce qu'AWS en sait. La piste sera proposée à la "
        "déclaration dans ACE quand elle sera qualifiée dans Boond."
    )
    prospect_incomplete_heading: str = "Co-sell AWS · piste à compléter"
    prospect_incomplete: str = (
        "Cette piste n'est pas encore envoyée à AWS comme prospect. À renseigner ou à corriger "
        "dans Boond :"
    )
    prospect_refused: str = (
        "Partner Central a refusé de créer le prospect de cette piste ({code}). Vérifiez dans "
        "Boond la société et le contact : l'agent réessaiera quand ils auront changé."
    )
    prospect_known: str = "Prospect Partner Central {lead} · {company}."
    prospect_motion: str = "Prochaine étape conseillée : {motion}."
    prospect_not_enriched: str = "AWS n'a pas pu enrichir ce prospect : {reason}."
    prospect_lost: str = (
        "La piste est perdue ou abandonnée dans Boond. Pour l'indiquer à AWS, ouvrez le prospect "
        "{lead} dans Partner Central et disqualifiez-le : l'agent ne le fait pas lui-même."
    )
    prospect_followed: str = "Cette opportunité fait suite au prospect Partner Central {lead}."

    # Notes with nothing to decide (``enrichment_tracking``, ``invitations``).
    enrichment_first: str = "Co-sell AWS · enrichissement AWS au {date}"
    enrichment_changed: str = "Co-sell AWS · évolution de l'enrichissement AWS au {date}"
    summary_first: str = "Co-sell AWS · ce qu'AWS sait de ce client au {date}"
    summary_changed: str = "Co-sell AWS · ce qu'AWS sait de ce client, mis à jour le {date}"
    summary_known: str = "Client : {value}"
    summary_opportunities: str = "Opportunités AWS en cours : {value}"
    summary_leads: str = "Prospects AWS liés : {value}"
    summary_scores: str = (
        "Les scores (High, Medium, Low) sont l'estimation par AWS de l'intérêt du client."
    )
    summary_next: str = "Prochaine étape conseillée : {action}."
    enrichment_company: str = "Société Boond {company} · {title}."
    enrichment_account: str = "compte client Partner Central {account}"
    enrichment_lead: str = "lead Partner Central {lead}"
    enrichment_promising: str = (
        "AWS juge ce compte prometteur ({reasons}) : une piste de co-sell à ouvrir."
    )
    enrichment_footer: str = (
        "Note de {agent}, sans décision à prendre : rien n'est écrit dans Partner Central."
    )
    invitation_heading: str = "Co-sell AWS · invitation à accepter"
    invitation_heading_dated: str = "Co-sell AWS · invitation à accepter avant le {deadline}"
    invitation: str = "Invitation Partner Central {invitation} ({kind})."
    invitation_opportunity: str = "opportunité"
    invitation_lead: str = "lead"
    invitation_plan: str = "plan de compte"
    invitation_customer: str = "Client : {value}"
    invitation_subject: str = "Objet : {value}"
    invitation_context: str = "Contexte : {value}"
    invitation_sender: str = "Envoyée par : {value}"
    invitation_no_company: str = "Aucune société Boond ne correspond sûrement à ce client."
    invitation_company: str = "Société Boond la plus probable : {company}, sans opportunité proche."
    invitation_near: str = (
        "Société Boond la plus probable : {company} ; opportunité la plus proche : {opportunity}."
    )
    invitation_answer: str = (
        "Pour y répondre, ouvrez-la dans Partner Central et acceptez-la ou refusez-la. "
        "Sans réponse, elle expire et AWS ne la partage plus."
    )
    invitation_footer: str = (
        "Note de {agent} : l'agent n'accepte ni ne refuse aucune invitation, "
        "et n'écrit rien dans Partner Central."
    )

    def __post_init__(self) -> None:
        if not self.agent.strip():
            raise ValueError("the agent needs a name")
        if not self.note_type.strip():
            raise ValueError("note_type is the name of a Boond action type")
        for name, default in _templates().items():
            allowed = _placeholders(default) | COMMON
            unknown = _placeholders(getattr(self, name)) - allowed
            if unknown:
                raise ValueError(
                    f"text {name!r}: unknown fields {sorted(unknown)}, expected {sorted(allowed)}"
                )

    def fill(self, template: str, **values: object) -> str:
        """``template`` with ``values``, the agent's name and the flag names."""
        flags = {field.name: getattr(self.flags, field.name) for field in fields(self.flags)}
        return template.format(agent=self.agent, **flags, **values)

    def title(self, action: Action, *, matched: bool = False) -> str:
        """What a proposal asks for; ``matched``: it points to an existing object."""
        if matched and action is Action.OPPORTUNITY_TO_ACE:
            return self.title_match
        return {
            Action.LEAD_TO_BOOND: self.title_lead,
            Action.OPPORTUNITY_TO_ACE: self.title_declare,
            Action.ACCOUNT_MAPPING: self.title_account,
            Action.PIPELINE_UPDATE: self.title_pipeline,
            Action.ACCOUNT_TO_PC: self.title_batch,
            Action.OPPORTUNITY_TO_LEAD: self.title_prospect,
        }[action]


COMMON: Final = frozenset({"agent", *(field.name for field in fields(FlagNames))})
"""Fields every template may use."""


def _templates() -> dict[str, str]:
    """Default of each template: every text but the names looked up as they are."""
    return {
        field.name: field.default
        for field in fields(Texts)
        if isinstance(field.default, str) and field.name not in {"agent", "note_type"}
    }


def _placeholders(template: str) -> frozenset[str]:
    """Fields of ``template``; ``{a.b}`` and ``{a[0]}`` are not supported and stay whole."""
    return frozenset(name for _, name, _, _ in Formatter().parse(template) if name is not None)


DEFAULT_TEXTS: Final = Texts()
