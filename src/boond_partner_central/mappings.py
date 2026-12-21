"""Propositions et correspondances Boond ↔ Partner Central (DynamoDB).

La table du stage ne contient que des identifiants, des scores, des états et
des horodatages : aucune donnée client (nom, contact, montant).

**Propositions.** Chaque flux de l'agent propose une action sur un objet
source, qu'un humain valide ou refuse avant toute écriture. Avec
``lead_to_boond``, un lead Partner Central devient, ou rejoint, une société
Boond. Avec ``opportunity_to_ace``, une opportunité Boond « aws » devient une
opportunité ACE. Avec ``account_mapping``, une société Boond est rapprochée
d'un compte client Partner Central. Avec ``pipeline_update``, une opportunité
ACE est mise à jour d'après Boond.

Il y a au plus une proposition par objet source et par action
(``pk`` = objet source, ``sk`` = ``proposal#<action>``), pour une version
donnée de cet objet. Les états suivent ``TRANSITIONS``. Une nouvelle version
remplace une proposition en attente de décision. Une décision est définitive
pour l'objet, sauf pour ``pipeline_update`` : une proposition refusée n'est
jamais reproposée, et un objet déjà déclaré ou rapproché ne l'est pas deux
fois. Chaque correction de pipeline est en revanche une proposition nouvelle,
sauf tant qu'une correction validée attend son écriture.

**Validation.** ``review`` désigne l'action Boond où le commercial décide
(``boond_partner_central.review``) ; elle change avec chaque version proposée. Une écriture
dans Partner Central passe ensuite par ``confirming`` : Partner Central attend
une confirmation, que le commercial donne sur une seconde action Boond
(``boond_partner_central.confirmation``). La table n'en garde que les identifiants
(``Confirmation``), jamais le contenu de l'écriture.

**Liens.** Quand une proposition est écrite, le lien entre l'objet Boond et
l'objet Partner Central est enregistré dans la même transaction
(``pk`` = objet Boond, ``sk`` = objet Partner Central).

**Index.** ``by-partner-central`` (``sk``, ``pk``) retrouve les objets Boond
liés à un objet Partner Central ; ``by-state`` (``state``, ``updated_at``)
liste les propositions dans un état, pour la synthèse du lundi.
"""

import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from boond_partner_central import journal

if TYPE_CHECKING:
    from types_boto3_dynamodb.service_resource import Table

PARTITION_KEY = "pk"
SORT_KEY = "sk"
BY_PARTNER_CENTRAL_INDEX = "by-partner-central"
BY_STATE_INDEX = "by-state"
STATE_ATTRIBUTE = "state"
UPDATED_AT_ATTRIBUTE = "updated_at"

AGENT = "agent"
LEASE_SECONDS = 900
"""Durée de la réservation d'une écriture vers Boond (``MappingStore.claim``)."""
"""Auteur des propositions et des écritures faites par l'agent lui-même."""

_PROPOSAL_PREFIX = "proposal#"
_ERROR_CODE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_SESSION_ID = re.compile(r"session-[A-Za-z0-9-]{1,80}")
_TOOL_USE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_CONFIRMATION_FIELDS = (
    "confirmation",
    "pc_session",
    "pc_tool_uses",
    "confirm_requested_at",
    "pc_created",
)
_ACTOR = re.compile(r"[A-Za-z0-9_.:@-]{1,128}")


class System(StrEnum):
    BOOND = "boond"
    PARTNER_CENTRAL = "pc"


_KINDS: Mapping[System, frozenset[str]] = {
    System.BOOND: frozenset({"company", "opportunity", "contact", "resource", "action"}),
    System.PARTNER_CENTRAL: frozenset({"lead", "opportunity", "account"}),
}


@dataclass(frozen=True)
class Ref:
    """Référence à un objet Boond ou Partner Central, par son identifiant."""

    system: System
    kind: str
    id: str

    def __post_init__(self) -> None:
        if self.kind not in _KINDS[self.system]:
            raise ValueError(f"type d'objet inconnu pour {self.system.value} : {self.kind!r}")
        if not self.id or "#" in self.id:
            raise ValueError(f"identifiant invalide : {self.id!r}")

    @property
    def key(self) -> str:
        return f"{self.system.value}#{self.kind}#{self.id}"

    @classmethod
    def parse(cls, key: str) -> "Ref":
        system, kind, ident = key.split("#", 2)
        return cls(System(system), kind, ident)


def boond(kind: str, ident: str | int) -> Ref:
    return Ref(System.BOOND, kind, str(ident))


def partner_central(kind: str, ident: str) -> Ref:
    return Ref(System.PARTNER_CENTRAL, kind, ident)


class Action(StrEnum):
    LEAD_TO_BOOND = "lead_to_boond"
    OPPORTUNITY_TO_ACE = "opportunity_to_ace"
    ACCOUNT_MAPPING = "account_mapping"
    PIPELINE_UPDATE = "pipeline_update"


class State(StrEnum):
    PROPOSED = "proposed"
    VALIDATED = "validated"
    CONFIRMING = "confirming"
    REFUSED = "refused"
    WRITTEN = "written"
    ERROR = "error"


OPEN_STATES: Final = (State.PROPOSED, State.VALIDATED, State.CONFIRMING)
"""États d'une proposition qui attend encore une décision ou une écriture."""


TRANSITIONS: Mapping[State, frozenset[State]] = {
    State.PROPOSED: frozenset({State.VALIDATED, State.REFUSED}),
    State.VALIDATED: frozenset({State.CONFIRMING, State.WRITTEN, State.ERROR}),
    State.CONFIRMING: frozenset({State.CONFIRMING, State.WRITTEN, State.REFUSED, State.ERROR}),
    State.ERROR: frozenset({State.CONFIRMING, State.WRITTEN, State.ERROR}),
    State.REFUSED: frozenset(),
    State.WRITTEN: frozenset(),
}
"""Transitions permises d'une même version ; une nouvelle version repart de ``proposed``."""

RENEWABLE: frozenset[Action] = frozenset({Action.PIPELINE_UPDATE})
"""Actions qu'une nouvelle version peut reproposer après une décision."""


@dataclass(frozen=True)
class Subject:
    """Ce sur quoi porte une proposition : une action sur un objet source."""

    source: Ref
    action: Action

    @property
    def key(self) -> dict[str, str]:
        return {PARTITION_KEY: self.source.key, SORT_KEY: f"{_PROPOSAL_PREFIX}{self.action.value}"}

    def describe(self, version: str) -> str:
        return f"{self.source.key} {self.action.value} {version}"


@dataclass(frozen=True)
class Confirmation:
    """Écriture demandée à Partner Central, en attente de la confirmation du commercial."""

    action: Ref
    """Action Boond où le commercial confirme (flag « ACE à confirmer »)."""
    session_id: str
    """Session de l'agent MCP Partner Central qui attend la réponse (48 h)."""
    tool_use_ids: tuple[str, ...]
    """Appels d'outil Partner Central en attente d'approbation."""
    requested_at: str
    created: "Ref | None" = None
    """Objet déjà écrit par l'étape précédente (création), quand celle-ci attend la suivante."""

    def __post_init__(self) -> None:
        if self.action.system is not System.BOOND or self.action.kind != "action":
            raise ValueError(f"la confirmation se fait sur une action Boond : {self.action.key}")
        if not _SESSION_ID.fullmatch(self.session_id):
            raise ValueError(f"session Partner Central invalide : {self.session_id!r}")
        if not self.tool_use_ids or not all(map(_TOOL_USE_ID.fullmatch, self.tool_use_ids)):
            raise ValueError(f"appels d'outil invalides : {self.tool_use_ids!r}")


@dataclass(frozen=True)
class Proposal:
    source: Ref
    action: Action
    version: str
    state: State
    score: float | None
    target: Ref | None
    created_at: str
    updated_at: str
    proposed_by: str
    updated_by: str
    error_code: str | None
    review: Ref | None = None
    confirmation: Confirmation | None = None
    ace: Mapping[str, Any] | None = None
    """Choix de Claude pour le brouillon ACE (``boond_partner_central.ace_draft.AceChoices``)."""
    created: "Ref | None" = None
    """Objet déjà créé par une écriture vers Boond interrompue, à reprendre."""

    @property
    def subject(self) -> Subject:
        return Subject(self.source, self.action)


@dataclass(frozen=True)
class Link:
    boond: Ref
    partner_central: Ref
    score: float | None
    created_at: str
    created_by: str


class TransitionRefused(Exception):
    """La proposition n'est pas dans l'état ou la version attendus."""


def _check_actor(actor: str) -> str:
    if not _ACTOR.fullmatch(actor):
        raise ValueError(f"auteur invalide : {actor!r}")
    return actor


def _score(score: float | None) -> Decimal | None:
    if score is None:
        return None
    if not 0 <= score <= 1:
        raise ValueError(f"score hors de [0, 1] : {score}")
    return Decimal(str(round(score, 3)))


def _from_states(to: State) -> tuple[str, dict[str, str]]:
    """Condition « état de départ permis » pour passer à ``to``, et ses valeurs."""
    states = [s.value for s, targets in TRANSITIONS.items() if to in targets]
    names = [f":from{i}" for i in range(len(states))]
    return f"#state IN ({', '.join(names)})", dict(zip(names, states, strict=True))


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _fields(subject: Subject, version: str) -> dict[str, str]:
    """Champs du journal communs à une proposition : identifiants seulement."""
    return {"subject": subject.source.key, "action": subject.action.value, "version": version}


def _float(value: Any) -> float | None:
    return None if value is None else float(value)


def _optional_ref(key: str | None) -> Ref | None:
    return Ref.parse(key) if key else None


def _proposal_from_item(item: Mapping[str, Any]) -> Proposal:
    return Proposal(
        source=Ref.parse(item[PARTITION_KEY]),
        action=Action(item[SORT_KEY].removeprefix(_PROPOSAL_PREFIX)),
        version=item["version"],
        state=State(item[STATE_ATTRIBUTE]),
        score=_float(item.get("score")),
        target=_optional_ref(item.get("target")),
        created_at=item["created_at"],
        updated_at=item[UPDATED_AT_ATTRIBUTE],
        proposed_by=item["proposed_by"],
        updated_by=item["updated_by"],
        error_code=item.get("error_code"),
        review=_optional_ref(item.get("review")),
        confirmation=_confirmation_from_item(item),
        ace=item.get("ace"),
        created=_optional_ref(item.get("created")),
    )


def _confirmation_from_item(item: Mapping[str, Any]) -> Confirmation | None:
    if "confirmation" not in item:
        return None
    return Confirmation(
        action=Ref.parse(item["confirmation"]),
        session_id=item["pc_session"],
        tool_use_ids=tuple(item["pc_tool_uses"]),
        requested_at=item["confirm_requested_at"],
        created=_optional_ref(item.get("pc_created")),
    )


def _link_from_item(item: Mapping[str, Any]) -> Link:
    return Link(
        boond=Ref.parse(item[PARTITION_KEY]),
        partner_central=Ref.parse(item[SORT_KEY]),
        score=_float(item.get("score")),
        created_at=item["created_at"],
        created_by=item["created_by"],
    )


class MappingStore:
    """Accès à la table des correspondances d'un stage."""

    def __init__(self, table: "Table", clock: Callable[[], str] = _now) -> None:
        self._table = table
        self._clock = clock

    def propose(
        self,
        subject: Subject,
        version: str,
        score: float | None = None,
        target: Ref | None = None,
        ace: Mapping[str, Any] | None = None,
    ) -> bool:
        """Propose ``subject`` à ``version`` de son objet source.

        ``ace`` garde les choix de Claude pour un brouillon ACE : des codes de
        listes fermées et un montant, jamais de texte libre.

        Renvoie ``False`` sans rien écrire si cette version est déjà proposée,
        ou si une décision empêche de la reproposer (voir le module). Une
        nouvelle version perd l'action Boond de la précédente (``review``).
        """
        now = self._clock()
        values: dict[str, Any] = {
            ":version": version,
            ":proposed": State.PROPOSED.value,
            ":now": now,
            ":agent": AGENT,
        }
        if subject.action in RENEWABLE:
            values[":validated"] = State.VALIDATED.value
            values[":confirming"] = State.CONFIRMING.value
            replaceable = "NOT #state IN (:validated, :confirming)"
        else:
            replaceable = "#state = :proposed"
        sets = [
            "version = :version",
            "#state = :proposed",
            "created_at = if_not_exists(created_at, :now)",
            "updated_at = :now",
            "proposed_by = :agent",
            "updated_by = :agent",
        ]
        removes = ["error_code", "review", *_CONFIRMATION_FIELDS]
        fields: tuple[tuple[str, Any], ...] = (
            ("score", _score(score)),
            ("target", target.key if target else None),
            ("ace", dict(ace) if ace else None),
        )
        for name, value in fields:
            if value is None:
                removes.append(name)
            else:
                sets.append(f"{name} = :{name}")
                values[f":{name}"] = value
        try:
            self._table.update_item(
                Key=subject.key,
                UpdateExpression=f"SET {', '.join(sets)} REMOVE {', '.join(removes)}",
                ConditionExpression=(
                    f"attribute_not_exists(pk) OR (version <> :version AND {replaceable})"
                ),
                ExpressionAttributeNames={"#state": STATE_ATTRIBUTE},
                ExpressionAttributeValues=values,
            )
        except ClientError as error:
            if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise
        journal.record(
            "proposal.proposed",
            **_fields(subject, version),
            target=values.get(":target"),
            score=score,
        )
        return True

    def get(self, subject: Subject) -> Proposal | None:
        item = self._table.get_item(Key=subject.key, ConsistentRead=True).get("Item")
        return _proposal_from_item(item) if item else None

    def attach_review(self, subject: Subject, version: str, review: Ref) -> None:
        """Note l'action Boond où le commercial décide de ``version``, une seule fois."""
        if review.system is not System.BOOND or review.kind != "action":
            raise ValueError(f"la validation se fait sur une action Boond : {review.key}")
        self._set_if(
            subject,
            "SET review = :review",
            "version = :version AND #state = :proposed AND attribute_not_exists(review)",
            {":review": review.key, ":version": version, ":proposed": State.PROPOSED.value},
            refused="action de validation déjà notée",
        )
        journal.record("proposal.review_posted", **_fields(subject, version), review=review.key)

    def claim(self, subject: Subject, version: str, seconds: int = LEASE_SECONDS) -> bool:
        """Réserve pour ``seconds`` l'écriture vers Boond d'une proposition validée.

        Un seul run écrit à la fois ; une réservation expirée (run interrompu)
        peut être reprise. Renvoie ``False`` si un autre run écrit déjà.
        """
        now = self._clock()
        until = (datetime.fromisoformat(now) + timedelta(seconds=seconds)).isoformat()
        return self._set_if(
            subject,
            "SET lease_until = :until",
            "version = :version AND #state = :validated "
            "AND (attribute_not_exists(lease_until) OR lease_until < :now)",
            {
                ":until": until,
                ":now": now,
                ":version": version,
                ":validated": State.VALIDATED.value,
            },
        )

    def remember_created(self, subject: Subject, version: str, created: Ref) -> None:
        """Note un objet que l'écriture en cours vient de créer, pour le reprendre au besoin."""
        self._set_if(
            subject,
            "SET created = :created",
            "version = :version AND #state = :validated",
            {":created": created.key, ":version": version, ":validated": State.VALIDATED.value},
            refused="la proposition a changé",
        )

    def _set_if(
        self,
        subject: Subject,
        update: str,
        condition: str,
        values: Mapping[str, Any],
        refused: str = "",
    ) -> bool:
        """Mise à jour conditionnelle : ``False`` si la condition échoue, ou ``refused`` levé."""
        try:
            self._table.update_item(
                Key=subject.key,
                UpdateExpression=update,
                ConditionExpression=condition,
                ExpressionAttributeNames={"#state": STATE_ATTRIBUTE},
                ExpressionAttributeValues=dict(values),
            )
        except ClientError as error:
            if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            if refused:
                version = values[":version"]
                raise TransitionRefused(f"{subject.describe(version)} : {refused}") from None
            return False
        return True

    def validate(self, subject: Subject, version: str, actor: str) -> None:
        """Validation humaine de la version présentée au validateur."""
        self._transition(subject, version, State.VALIDATED, {"updated_by": _check_actor(actor)})

    def refuse(self, subject: Subject, version: str, actor: str) -> None:
        """Refus humain de la version présentée au validateur."""
        self._transition(subject, version, State.REFUSED, {"updated_by": _check_actor(actor)})

    def await_confirmation(
        self, subject: Subject, version: str, confirmation: Confirmation
    ) -> None:
        """Écriture demandée à Partner Central : la confirmation attend dans Boond."""
        self._transition(
            subject,
            version,
            State.CONFIRMING,
            {
                "updated_by": AGENT,
                "confirmation": confirmation.action.key,
                "pc_session": confirmation.session_id,
                "pc_tool_uses": list(confirmation.tool_use_ids),
                "confirm_requested_at": confirmation.requested_at,
                # Vide quand l'étape ne suit pas une création.
                "pc_created": getattr(confirmation.created, "key", ""),
            },
            remove=("error_code",),
        )

    def mark_error(self, subject: Subject, version: str, code: str) -> None:
        """Échec d'écriture : ``code`` est un code court, jamais un message libre."""
        if not _ERROR_CODE.fullmatch(code):
            raise ValueError(f"code d'erreur invalide : {code!r}")
        self._transition(subject, version, State.ERROR, {"updated_by": AGENT, "error_code": code})

    def _transition(
        self,
        subject: Subject,
        version: str,
        to: State,
        changes: Mapping[str, Any],
        remove: tuple[str, ...] = (),
    ) -> None:
        allowed, from_values = _from_states(to)
        values: dict[str, Any] = {
            ":to": to.value,
            ":now": self._clock(),
            ":version": version,
            **from_values,
        }
        sets = ["#state = :to", "updated_at = :now"]
        for name, value in changes.items():
            sets.append(f"{name} = :{name}")
            values[f":{name}"] = value
        update = "SET " + ", ".join(sets)
        if remove:
            update += " REMOVE " + ", ".join(remove)
        try:
            self._table.update_item(
                Key=subject.key,
                UpdateExpression=update,
                ConditionExpression=f"version = :version AND {allowed}",
                ExpressionAttributeNames={"#state": STATE_ATTRIBUTE},
                ExpressionAttributeValues=values,
            )
        except ClientError as error:
            if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
                raise TransitionRefused(
                    f"{subject.describe(version)} : passage à {to.value} refusé"
                ) from None
            raise
        journal.record(
            f"proposal.{to.value}",
            **_fields(subject, version),
            by=changes.get("updated_by"),
            error_code=changes.get("error_code"),
        )

    def mark_written(self, subject: Subject, version: str, target: Ref) -> None:
        """Écriture réussie : clôt la proposition et enregistre le lien, ensemble."""
        proposal = self.get(subject)
        if proposal is None or proposal.version != version:
            raise TransitionRefused(f"{subject.describe(version)} : version inconnue")
        source = subject.source
        if source.system is target.system:
            raise ValueError("la cible doit appartenir à l'autre système que la source")
        boond_ref, pc_ref = (source, target) if source.system is System.BOOND else (target, source)
        now = self._clock()
        link: dict[str, Any] = {
            PARTITION_KEY: boond_ref.key,
            SORT_KEY: pc_ref.key,
            "created_at": now,
            "created_by": AGENT,
            "action": subject.action.value,
        }
        score = _score(proposal.score)
        if score is not None:
            link["score"] = score
        allowed, from_values = _from_states(State.WRITTEN)
        # Le client d'une ressource DynamoDB sérialise lui-même les valeurs Python.
        try:
            self._table.meta.client.transact_write_items(
                TransactItems=[
                    {
                        "Update": {
                            "TableName": self._table.name,
                            "Key": subject.key,
                            "UpdateExpression": (
                                "SET #state = :written, target = :target, updated_at = :now, "
                                "updated_by = :agent REMOVE error_code, lease_until, created"
                            ),
                            "ConditionExpression": f"version = :version AND {allowed}",
                            "ExpressionAttributeNames": {"#state": STATE_ATTRIBUTE},
                            "ExpressionAttributeValues": {
                                ":written": State.WRITTEN.value,
                                ":target": target.key,
                                ":now": now,
                                ":agent": AGENT,
                                ":version": version,
                                **from_values,
                            },
                        }
                    },
                    {
                        "Put": {
                            "TableName": self._table.name,
                            "Item": link,
                        }
                    },
                ]
            )
        except ClientError as error:
            if error.response["Error"]["Code"] == "TransactionCanceledException":
                raise TransitionRefused(
                    f"{subject.describe(version)} : passage à written refusé"
                ) from None
            raise
        journal.record("proposal.written", **_fields(subject, version), target=target.key)

    def in_state(self, state: State) -> Iterator[Proposal]:
        """Propositions dans ``state``, des plus anciennes aux plus récentes."""
        kwargs: dict[str, Any] = {
            "IndexName": BY_STATE_INDEX,
            "KeyConditionExpression": Key(STATE_ATTRIBUTE).eq(state.value),
        }
        while True:
            page = self._table.query(**kwargs)
            yield from (_proposal_from_item(item) for item in page["Items"])
            if "LastEvaluatedKey" not in page:
                return
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def open_about(self, ref: Ref) -> list[Proposal]:
        """Propositions en cours (proposées, validées, en confirmation) sur ``ref``.

        ``ref`` est l'objet de la proposition ou l'objet rapproché (``target``).
        """
        return [
            proposal
            for state in OPEN_STATES
            for proposal in self.in_state(state)
            if ref in (proposal.source, proposal.target)
        ]

    def links_of(self, ref: Ref) -> list[Link]:
        """Liens écrits d'un objet Boond ou Partner Central."""
        if ref.system is System.BOOND:
            condition = Key(PARTITION_KEY).eq(ref.key) & Key(SORT_KEY).begins_with(
                f"{System.PARTNER_CENTRAL.value}#"
            )
            page = self._table.query(KeyConditionExpression=condition)
        else:
            page = self._table.query(
                IndexName=BY_PARTNER_CENTRAL_INDEX,
                KeyConditionExpression=Key(SORT_KEY).eq(ref.key),
            )
        return [_link_from_item(item) for item in page["Items"]]
