"""Enrichments last reported in Boond, kept in the links and proposals table.

Per account or lead (``pk`` = its reference, ``sk`` = ``enrichment``): the tracked values
last reported to Boond, the previous ones, the Boond company and the dates. AWS codes and
scores only, never customer data. A note is claimed here before it is posted (conditional
write on the previous values): two runs never post the same change twice. If Boond refuses
the note, the claim is undone and the next run tries again.
"""

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from boond_partner_central.aws_labels import SEGMENTS, in_words
from boond_partner_central.mappings import BY_PARTNER_CENTRAL_INDEX, PARTITION_KEY, SORT_KEY, Ref

if TYPE_CHECKING:
    from types_boto3_dynamodb.service_resource import Table

SNAPSHOT: Final = "enrichment"
"""Sort key of the enrichment last reported in Boond for an account or a lead."""

LABELS: Final = {
    "status": "Statut AWS",
    "planning": "Plan de compte avec AWS",
    "solution": "Score de solution",
    "marketplace": "Score Marketplace",
    "readiness": "Maturité du lead",
    "category": "Catégorie de solution",
    "segment": "Segment",
    "opportunities": "Opportunités AWS en cours",
}
"""Tracked values, in the order of the change lines."""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def fingerprint(tracked: Mapping[str, Any]) -> str:
    """Short fingerprint of the tracked values, to compare them in a condition."""
    text = json.dumps(tracked, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()[:32]


def _shown(value: Any) -> str:
    return ", ".join(map(str, value)) if isinstance(value, list) else str(value or "")


def changes(previous: Mapping[str, Any], current: Mapping[str, Any]) -> list[str]:
    """What changed between two sets of tracked values, for the salesperson."""
    lines = []
    for key, label in LABELS.items():
        before, after = _shown(previous.get(key)), _shown(current.get(key))
        if before != after:
            if key == "segment":
                before, after = in_words(SEGMENTS, before), in_words(SEGMENTS, after)
            lines.append(f"{label} : {before or '—'} → {after or '—'}")
    old, new = set(previous.get("programs") or []), set(current.get("programs") or [])
    lines += [f"Nouveau programme éligible : {program}" for program in sorted(new - old)]
    lines += [f"N'est plus éligible au programme : {program}" for program in sorted(old - new)]
    return lines


@dataclass(frozen=True)
class Reading:
    """What a run read of an account or a lead: its Boond company and tracked values."""

    ref: Ref
    company: Ref
    tracked: Mapping[str, Any]
    version: str
    """Modification date in Partner Central."""


@dataclass(frozen=True)
class Snapshot:
    """Enrichment last reported in Boond for an account or a lead."""

    ref: Ref
    company: Ref
    tracked: Mapping[str, Any]
    fingerprint: str
    version: str
    """Modification date in Partner Central when it was read."""
    noted_at: str | None
    """Date of the last note; none for a lead recorded without a note."""
    previous: Mapping[str, Any] | None = None
    changed_at: str | None = None
    """Date of the last note: first enrichment or change."""

    @property
    def change_lines(self) -> list[str]:
        if self.previous is None:
            return ["Premier enrichissement AWS"]
        return changes(self.previous, self.tracked)


def _snapshot(item: Mapping[str, Any]) -> Snapshot:
    return Snapshot(
        ref=Ref.parse(item[PARTITION_KEY]),
        company=Ref.parse(item["company"]),
        tracked=item["tracked"],
        fingerprint=item["fingerprint"],
        version=item["version"],
        noted_at=item.get("noted_at"),
        previous=item.get("previous"),
        changed_at=item.get("changed_at"),
    )


class EnrichmentSnapshots:
    """The enrichments last reported in Boond, kept in the links and proposals table."""

    def __init__(self, table: "Table", clock: Callable[[], str] = _now) -> None:
        self._table = table
        self._clock = clock

    def get(self, ref: Ref) -> Snapshot | None:
        key = {PARTITION_KEY: ref.key, SORT_KEY: SNAPSHOT}
        item = self._table.get_item(Key=key, ConsistentRead=True).get("Item")
        return _snapshot(item) if item and "fingerprint" in item else None

    def claim(self, reading: Reading, previous: Snapshot | None, *, noted: bool = True) -> bool:
        """Record ``reading`` if the table still holds ``previous``; ``False`` otherwise.

        ``noted``: a note is posted for it (first enrichment or change).
        """
        now = self._clock()
        item: dict[str, Any] = {
            PARTITION_KEY: reading.ref.key,
            SORT_KEY: SNAPSHOT,
            "company": reading.company.key,
            "tracked": dict(reading.tracked),
            "fingerprint": fingerprint(reading.tracked),
            "version": reading.version,
        }
        if noted:
            item |= {"noted_at": now, "changed_at": now}
            if previous is not None:
                item["previous"] = dict(previous.tracked)
        try:
            if previous is None:
                self._table.put_item(
                    Item=item, ConditionExpression="attribute_not_exists(fingerprint)"
                )
            else:
                self._table.put_item(
                    Item=item,
                    ConditionExpression="fingerprint = :before",
                    ExpressionAttributeValues={":before": previous.fingerprint},
                )
        except ClientError as error:
            if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise
        return True

    def release(self, ref: Ref, claimed: Mapping[str, Any], previous: Snapshot | None) -> None:
        """Undo a claim whose note could not be posted: the next run tries again.

        A first claim leaves an item with its key only, which counts as no enrichment: the
        agent has no right to delete from the table.
        """
        item: dict[str, Any] = {PARTITION_KEY: ref.key, SORT_KEY: SNAPSHOT}
        if previous is not None:
            values = {
                "company": previous.company.key,
                "tracked": dict(previous.tracked),
                "fingerprint": previous.fingerprint,
                "version": previous.version,
                "noted_at": previous.noted_at,
                "changed_at": previous.changed_at,
                "previous": dict(previous.previous) if previous.previous is not None else None,
            }
            item |= {name: value for name, value in values.items() if value is not None}
        self._table.put_item(
            Item=item,
            ConditionExpression="fingerprint = :claimed",
            ExpressionAttributeValues={":claimed": fingerprint(claimed)},
        )

    def seen(self, ref: Ref, version: str) -> None:
        """Note that ``version`` was read, with no change to report."""
        self._table.update_item(
            Key={PARTITION_KEY: ref.key, SORT_KEY: SNAPSHOT},
            UpdateExpression="SET version = :version",
            ConditionExpression="attribute_exists(pk)",
            ExpressionAttributeValues={":version": version},
        )

    def all(self) -> dict[Ref, Snapshot]:
        """Every enrichment last reported in Boond, read once per run (``by-partner-central``).

        The index may lag a few seconds behind the table: a claim on a stale value fails, and
        the next run tries again.
        """
        kwargs: dict[str, Any] = {
            "IndexName": BY_PARTNER_CENTRAL_INDEX,
            "KeyConditionExpression": Key(SORT_KEY).eq(SNAPSHOT),
        }
        found: dict[Ref, Snapshot] = {}
        while True:
            page = self._table.query(**kwargs)
            claimed = [item for item in page["Items"] if "fingerprint" in item]
            found.update((s.ref, s) for s in map(_snapshot, claimed))
            if "LastEvaluatedKey" not in page:
                return found
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def recent_changes(self, since: str) -> list[Snapshot]:
        """Notes posted since ``since`` (ISO 8601), most recent first."""
        found = [s for s in self.all().values() if (s.changed_at or "") >= since]
        return sorted(found, key=lambda snapshot: snapshot.changed_at or "", reverse=True)
