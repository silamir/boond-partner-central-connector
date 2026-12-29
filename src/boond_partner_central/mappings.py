"""Proposals and links between Boond and Partner Central (DynamoDB).

The table holds only identifiers, scores, states and timestamps: no customer data (name,
contact, amount).

**Proposals.** Each agent flow proposes an action on a source object, which a human validates
or refuses before anything is written. With ``lead_to_boond``, a Partner Central lead becomes,
or joins, a Boond company. With ``opportunity_to_ace``, an "aws" Boond opportunity becomes an
ACE opportunity. With ``opportunity_to_lead``, one that is still a lead becomes, or joins, a
Partner Central prospect. With ``account_mapping``, a Boond company is matched with a Partner
Central customer account. With ``pipeline_update``, an ACE opportunity is updated from Boond.

There is at most one proposal per source object and per action (``pk`` = source object,
``sk`` = ``proposal#<action>``), for a given version of that object. States follow
``TRANSITIONS``. A new version replaces a proposal awaiting a decision. A decision is final
for the object, except for ``pipeline_update``: a refused proposal is never proposed again,
and an object already declared or matched is not declared or matched twice. Each pipeline
correction, however, is a new proposal, except while a validated correction is waiting to be
written.

**Validation.** ``review`` is the Boond action where the salesperson decides
(``boond_partner_central.review``); it changes with each proposed version. A write to Partner
Central then goes through ``confirming``: Partner Central waits for a confirmation, which the
salesperson gives on a second Boond action (``boond_partner_central.confirmation``). The table
keeps only its identifiers (``Confirmation``), never the content of the write.

**Links.** When a proposal is written, the link between the Boond object and the Partner
Central object is recorded in the same transaction (``pk`` = Boond object, ``sk`` = Partner
Central object).

**Indexes.** ``by-partner-central`` (``sk``, ``pk``) finds the Boond objects linked to a
Partner Central object; ``by-state`` (``state``, ``updated_at``) lists the proposals in a
state, for the Monday digest.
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
"""Author of the proposals and writes made by the agent itself."""
LEASE_SECONDS = 900
"""Duration of the lease on a write to Boond (``MappingStore.claim``)."""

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
    System.PARTNER_CENTRAL: frozenset({"lead", "opportunity", "account", "invitation"}),
}


@dataclass(frozen=True)
class Ref:
    """Reference to a Boond or Partner Central object, by its identifier."""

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
    OPPORTUNITY_TO_LEAD = "opportunity_to_lead"
    """A Boond opportunity still at the lead stage, linked to a Partner Central prospect or
    created as one (``boond_partner_central.prospect_sync``)."""
    ACCOUNT_TO_PC = "account_to_pc"
    """A Boond company sent to Partner Central as a customer account, in a batch
    (``boond_partner_central.account_batches``)."""


class State(StrEnum):
    PROPOSED = "proposed"
    VALIDATED = "validated"
    CONFIRMING = "confirming"
    REFUSED = "refused"
    WRITTEN = "written"
    ERROR = "error"


OPEN_STATES: Final = (State.PROPOSED, State.VALIDATED, State.CONFIRMING)
"""States of a proposal still waiting for a decision or a write."""


TRANSITIONS: Mapping[State, frozenset[State]] = {
    State.PROPOSED: frozenset({State.VALIDATED, State.REFUSED}),
    State.VALIDATED: frozenset({State.CONFIRMING, State.WRITTEN, State.ERROR}),
    State.CONFIRMING: frozenset({State.CONFIRMING, State.WRITTEN, State.REFUSED, State.ERROR}),
    State.ERROR: frozenset({State.CONFIRMING, State.WRITTEN, State.ERROR}),
    State.REFUSED: frozenset(),
    State.WRITTEN: frozenset(),
}
"""Allowed transitions within one version; a new version starts again from ``proposed``."""

RENEWABLE: frozenset[Action] = frozenset(
    {Action.PIPELINE_UPDATE, Action.ACCOUNT_TO_PC, Action.OPPORTUNITY_TO_LEAD}
)
"""Actions that a new version can propose again after a decision.

``account_to_pc`` chooses itself which companies to propose again: only those whose send
stopped because the company changed in Boond (``boond_partner_central.account_batches``).
``opportunity_to_lead`` proposes again only an opportunity with no prospect yet
(``boond_partner_central.prospect_plan``)."""


@dataclass(frozen=True)
class Subject:
    """What a proposal is about: an action on a source object."""

    source: Ref
    action: Action

    @property
    def key(self) -> dict[str, str]:
        return {PARTITION_KEY: self.source.key, SORT_KEY: f"{_PROPOSAL_PREFIX}{self.action.value}"}

    def describe(self, version: str) -> str:
        return f"{self.source.key} {self.action.value} {version}"


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


@dataclass(frozen=True)
class Confirmation:
    """Write awaiting the salesperson's confirmation in Boond.

    Requested from the Partner Central MCP agent (``session_id`` and ``tool_use_ids``), or
    direct: with an empty session, the connector itself makes the write once it is confirmed
    (``boond_partner_central.account_push``: the agent cannot create customer accounts).
    """

    action: Ref
    """Boond action where the salesperson confirms ("ACE à confirmer" flag)."""
    session_id: str
    """Session of the Partner Central MCP agent that waits for the answer (48 h); empty for a
    direct write."""
    tool_use_ids: tuple[str, ...]
    """Partner Central tool calls awaiting approval; none for a direct write."""
    requested_at: str
    created: "Ref | None" = None
    """Object already written by the previous step (a creation), when a next step is waiting."""

    def __post_init__(self) -> None:
        not_on_action = f"la confirmation se fait sur une action Boond : {self.action.key}"
        _require(self.action.system is System.BOOND, not_on_action)
        _require(self.action.kind == "action", not_on_action)
        if self.direct:
            _require(
                not self.tool_use_ids, "une écriture directe n'a pas d'appel d'outil à approuver"
            )
            return
        session = _SESSION_ID.fullmatch(self.session_id) is not None
        _require(session, f"session Partner Central invalide : {self.session_id!r}")
        invalid_calls = f"appels d'outil invalides : {self.tool_use_ids!r}"
        _require(len(self.tool_use_ids) > 0, invalid_calls)
        _require(all(map(_TOOL_USE_ID.fullmatch, self.tool_use_ids)), invalid_calls)

    @property
    def direct(self) -> bool:
        """The connector makes the write itself, with no Partner Central session."""
        return not self.session_id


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
    """Claude's choices for the ACE draft (``boond_partner_central.ace_draft.AceChoices``)."""
    created: "Ref | None" = None
    """Object already created by an interrupted write to Boond, to reuse when resuming."""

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
    """The proposal is not in the expected state or version."""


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
    """Return the "allowed starting state" condition for moving to ``to``, and its values."""
    states = [s.value for s, targets in TRANSITIONS.items() if to in targets]
    names = [f":from{i}" for i in range(len(states))]
    return f"#state IN ({', '.join(names)})", dict(zip(names, states, strict=True))


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _fields(subject: Subject, version: str) -> dict[str, str]:
    """Return the run log fields common to a proposal's events: identifiers only."""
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
    """Access to the links and proposals table."""

    def __init__(self, table: "Table", clock: Callable[[], str] = _now) -> None:
        self._table = table
        self._clock = clock

    @property
    def table(self) -> "Table":
        """The table, for what it also keeps (``enrichment_snapshots``)."""
        return self._table

    def propose(
        self,
        subject: Subject,
        version: str,
        score: float | None = None,
        target: Ref | None = None,
        ace: Mapping[str, Any] | None = None,
    ) -> bool:
        """Propose ``subject`` at ``version`` of its source object.

        ``ace`` keeps Claude's choices for an ACE draft: codes from closed lists and an
        amount, never free text.

        Return ``False`` without writing anything if this version is already proposed, or if a
        decision prevents proposing it again (see the module docstring). A new version drops
        the Boond action of the previous one (``review``).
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
        """Record the Boond action where the salesperson decides on ``version``, only once."""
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
        """Reserve the write of a validated proposal to Boond for ``seconds``.

        Only one run writes at a time; an expired lease (interrupted run) can be taken over.
        Return ``False`` if another run is already writing.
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
        """Record an object the current write has just created, to reuse it if needed."""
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
        """Conditional update: ``False`` if the condition fails, or ``refused`` raised if set."""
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
        """Human validation of the version shown to the validator."""
        self._transition(subject, version, State.VALIDATED, {"updated_by": _check_actor(actor)})

    def refuse(self, subject: Subject, version: str, actor: str) -> None:
        """Human refusal of the version shown to the validator."""
        self._transition(subject, version, State.REFUSED, {"updated_by": _check_actor(actor)})

    def await_confirmation(
        self, subject: Subject, version: str, confirmation: Confirmation
    ) -> None:
        """Write requested from Partner Central: the confirmation waits in Boond."""
        self._transition(
            subject,
            version,
            State.CONFIRMING,
            {
                "updated_by": AGENT,
                "confirmation": confirmation.action.key,
                "pc_session": confirmation.session_id,  # empty for a direct write
                "pc_tool_uses": list(confirmation.tool_use_ids),
                "confirm_requested_at": confirmation.requested_at,
                # Empty when the step does not follow a creation.
                "pc_created": getattr(confirmation.created, "key", ""),
            },
            remove=("error_code",),
        )

    def mark_error(self, subject: Subject, version: str, code: str) -> None:
        """Write failure: ``code`` is a short code, never a free-form message."""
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
        """Successful write: close the proposal and record the link, in one transaction."""
        proposal = self.get(subject)
        if proposal is None or proposal.version != version:
            raise TransitionRefused(f"{subject.describe(version)} : version inconnue")
        source = subject.source
        if source.system is target.system:
            raise ValueError("la cible doit appartenir à l'autre système que la source")
        boond_ref, pc_ref = (source, target) if source.system is System.BOOND else (target, source)
        now = self._clock()
        link: dict[str, Any] = {
            "created_at": now,
            "created_by": AGENT,
            "action": subject.action.value,
        }
        score = _score(proposal.score)
        if score is not None:
            link["score"] = score
        allowed, from_values = _from_states(State.WRITTEN)
        # The client of a DynamoDB resource serializes Python values itself.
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
                        # A pair already linked keeps its link: creation, author and score
                        # (a pipeline fix writes to a linked pair).
                        "Update": {
                            "TableName": self._table.name,
                            "Key": {PARTITION_KEY: boond_ref.key, SORT_KEY: pc_ref.key},
                            "UpdateExpression": "SET "
                            + ", ".join(f"#{n} = if_not_exists(#{n}, :{n})" for n in link),
                            "ExpressionAttributeNames": {f"#{n}": n for n in link},
                            "ExpressionAttributeValues": {f":{n}": v for n, v in link.items()},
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
        """Return the proposals in ``state``, from oldest to newest."""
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
        """Return the open proposals (proposed, validated, confirming) about ``ref``.

        ``ref`` is the proposal's source object or the matched object (``target``).
        """
        return [
            proposal
            for state in OPEN_STATES
            for proposal in self.in_state(state)
            if ref in (proposal.source, proposal.target)
        ]

    def links_of(self, ref: Ref) -> list[Link]:
        """Return the written links of a Boond or Partner Central object."""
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
