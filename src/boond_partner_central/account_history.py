"""Status of each account over time.

The account map is computed again on each run (``boond_partner_central.account_map``). Here,
the links and proposals table keeps, for each company of the map (``pk`` = its reference,
``sk`` = ``account-status``), its status, the date it took it and the previous status:
identifiers and statuses only, never a name.

``follow`` compares a map with what the table holds, dates each status, and lists the changes
of the last ``CHANGES_DAYS`` days for the weekly digest. It writes to the table only when
asked: a dry run sees the same changes without recording them. A company that leaves the map
(no signal and no open opportunity any more) is kept as ``absent``. The first map recorded is
the starting point: it is not a change.
"""

import asyncio
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from boond_partner_central.account_map import (
    CHANGES_DAYS,
    STATUS_LABELS,
    AccountMap,
    Status,
    StatusChange,
)
from boond_partner_central.account_sources import Sources
from boond_partner_central.boond_companies import company_facts
from boond_partner_central.boond_records import BoondReadError
from boond_partner_central.mappings import BY_PARTNER_CENTRAL_INDEX, PARTITION_KEY, SORT_KEY, Ref

if TYPE_CHECKING:
    from types_boto3_dynamodb.service_resource import Table

STATUS_KEY: Final = "account-status"
"""Sort key of the status of a company."""
ABSENT: Final = "absent"
"""Status of a company that is not, or no longer, in the map."""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def label(status: str) -> str:
    return "Hors de la carte" if status == ABSENT else STATUS_LABELS[Status(status)]


@dataclass(frozen=True)
class StatusRecord:
    company: Ref
    status: str
    since: str
    """Date of the last change (``YYYY-MM-DD``)."""
    previous: str | None = None
    """Status before the last change; none for a company of the first map recorded."""


class StatusHistory:
    """Last known status of each company, in the links and proposals table."""

    def __init__(self, table: "Table", clock: Callable[[], str] = _now) -> None:
        self._table = table
        self._clock = clock

    def all(self) -> dict[Ref, StatusRecord]:
        kwargs: dict[str, Any] = {
            "IndexName": BY_PARTNER_CENTRAL_INDEX,
            "KeyConditionExpression": Key(SORT_KEY).eq(STATUS_KEY),
        }
        found: dict[Ref, StatusRecord] = {}
        while True:
            page = self._table.query(**kwargs)
            for item in page["Items"]:
                company = Ref.parse(str(item[PARTITION_KEY]))
                previous = item.get("previous_status")
                found[company] = StatusRecord(
                    company,
                    str(item["account_status"]),
                    str(item["since"]),
                    str(previous) if previous else None,
                )
            if "LastEvaluatedKey" not in page:
                return found
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def save(self, record: StatusRecord, known: StatusRecord | None) -> bool:
        """Record a change if the table still holds ``known``; ``False`` otherwise."""
        values = {":status": record.status, ":since": record.since, ":now": self._clock()}
        update = "SET account_status = :status, since = :since, recorded_at = :now"
        if record.previous is not None:
            update += ", previous_status = :previous"
            values[":previous"] = record.previous
        condition = "attribute_not_exists(pk)"
        if known is not None:
            condition = "account_status = :known"
            values[":known"] = known.status
        try:
            self._table.update_item(
                Key={PARTITION_KEY: record.company.key, SORT_KEY: STATUS_KEY},
                UpdateExpression=update,
                ConditionExpression=condition,
                ExpressionAttributeValues=values,
            )
        except ClientError as error:
            if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False  # another run has just recorded it
            raise
        return True


def transitions(
    known: Mapping[Ref, StatusRecord], current: Mapping[Ref, str], today: date
) -> dict[Ref, StatusRecord]:
    """Statuses to record: new companies, changed statuses, companies out of the map."""
    everyone = dict.fromkeys(known, ABSENT) | dict(current)
    newcomer = ABSENT if known else None
    moved = {}
    for company, status in everyone.items():
        before = known[company].status if company in known else newcomer
        if status != before:
            moved[company] = StatusRecord(company, status, today.isoformat(), before)
    return moved


def _save(
    history: StatusHistory, moved: Iterable[StatusRecord], known: Mapping[Ref, StatusRecord]
) -> None:
    for record in moved:
        history.save(record, known.get(record.company))


async def _names(
    sources: Sources, found: AccountMap, records: Iterable[StatusRecord]
) -> dict[Ref, str]:
    """Name of each company of ``records``; those Boond no longer reads are left out."""
    names = {account.company: account.name for account in found.accounts}
    for record in records:
        if record.company not in names:
            try:
                facts = await company_facts(sources.boond, record.company)
            except BoondReadError:
                continue
            names[record.company] = facts.name
    return names


async def follow(sources: Sources, found: AccountMap, *, record: bool) -> AccountMap:
    """``found`` with the date of each status and the recent changes; ``record`` keeps them."""
    history = StatusHistory(sources.store.table)
    known = await asyncio.to_thread(history.all)
    current = {account.company: account.status.value for account in found.accounts}
    moved = transitions(known, current, found.generated_on)
    if record:
        await asyncio.to_thread(_save, history, moved.values(), known)
    merged = known | moved
    since = (found.generated_on - timedelta(days=CHANGES_DAYS)).isoformat()
    recent = sorted(
        (r for r in merged.values() if r.previous is not None and r.since >= since),
        key=lambda r: r.since,
        reverse=True,
    )
    names = await _names(sources, found, recent)
    return replace(
        found,
        accounts=tuple(replace(a, since=merged[a.company].since) for a in found.accounts),
        status_changes=tuple(
            StatusChange(
                r.company,
                names[r.company],
                label(r.previous or ABSENT),
                label(r.status),
                date.fromisoformat(r.since),
            )
            for r in recent
            if r.company in names
        ),
    )
