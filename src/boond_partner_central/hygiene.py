"""Pipeline hygiene: gaps between Boond and ACE, dormant opportunities.

Pairs come from the links written in the table (confirmed matches and ACE
declarations): for each ACE opportunity in the catalog, the index by Partner
Central object gives the linked Boond opportunity. Nothing is written: this module
only reads and compares, for the Monday digest and for Claude.

Gaps found on a pair:

- **stage**: the ACE stage does not match the stage of the Boond state, per the
    partner's state mapping (``Settings.boond_states``; Boond states outside
    co-sell are not compared);
- **close date**: the ACE date differs from the Boond one, for an opportunity
    still open on both sides;
- **amount**: ACE has no estimated AWS spend while the opportunity is open. The
    Boond amount (services, in euros) and the ACE spend (monthly AWS consumption,
    in dollars) do not measure the same thing: their values are not compared.

An open opportunity is **dormant** when it has not changed for
``DORMANT_AFTER``, on either side.
"""

import asyncio
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final

from boond_partner_central.boond_records import BoondReadError, attribute, call, read_record
from boond_partner_central.mappings import MappingStore, Ref, partner_central
from boond_partner_central.partner_central_reader import PartnerCentralReader
from boond_partner_central.review_queue import ToolCaller

DORMANT_AFTER: Final = timedelta(days=30)
"""Inactivity threshold: an open opportunity unchanged for this long is dormant."""

OPEN_ACE_STAGES: Final = frozenset(
    {"Prospect", "Qualified", "Technical Validation", "Business Validation", "Committed"}
)

STATES_DICTIONARY: Final = "setting.state.opportunity"


def _day(value: str | None) -> date | None:
    return date.fromisoformat(value[:10]) if value else None


def _instant(value: Any) -> datetime | None:
    if not value:
        return None
    moment = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return moment.astimezone(UTC) if moment.tzinfo else moment.replace(tzinfo=UTC)


@dataclass(frozen=True)
class AceSide:
    ref: Ref
    stage: str | None
    target_close: date | None
    monthly_spend: float | None
    updated: datetime | None

    @classmethod
    def from_summary(cls, summary: Mapping[str, Any]) -> "AceSide":
        """ACE side of a ``ListOpportunities`` summary."""
        life_cycle = summary.get("LifeCycle") or {}
        spends = (summary.get("Project") or {}).get("ExpectedCustomerSpend") or []
        amounts = [float(spend["Amount"]) for spend in spends if spend.get("Amount")]
        return cls(
            ref=partner_central("opportunity", summary["Id"]),
            stage=life_cycle.get("Stage"),
            target_close=_day(life_cycle.get("TargetCloseDate")),
            monthly_spend=sum(amounts) if amounts else None,
            updated=_instant(summary.get("LastModifiedDate")),
        )

    @property
    def is_open(self) -> bool:
        return self.stage in OPEN_ACE_STAGES


@dataclass(frozen=True)
class BoondSide:
    ref: Ref
    state: int | None
    closing: date | None
    updated: datetime | None

    ace_stage: str | None
    """ACE stage matching the Boond state; none for a state outside co-sell."""

    @classmethod
    def from_record(
        cls, ref: Ref, data: Mapping[str, Any], states: Mapping[int, str]
    ) -> "BoondSide":
        """Boond side of a ``boond_opportunities_information`` view.

        ``states`` gives the ACE stage of each Boond state (``Settings.boond_states``).
        """
        raw = attribute(data, "state")
        state = int(raw) if raw.lstrip("-").isdigit() else None
        return cls(
            ref=ref,
            state=state,
            closing=_day(attribute(data, "closingDate")),
            updated=_instant(attribute(data, "updateDate")),
            ace_stage=None if state is None else states.get(state),
        )


@dataclass(frozen=True)
class Gap:
    kind: str
    """``stage``, ``close_date``, ``spend``, ``dormant`` or ``boond_unreadable``."""
    boond: str | None
    ace: str | None


def dormant(updated: datetime | None, now: datetime) -> bool:
    return updated is not None and now - updated > DORMANT_AFTER


def compare(boond: BoondSide, ace: AceSide, now: datetime) -> list[Gap]:
    """Gaps between a Boond opportunity and the ACE opportunity linked to it."""
    gaps = []
    expected = boond.ace_stage
    if expected is not None and expected != ace.stage:
        gaps.append(Gap("stage", expected, ace.stage))
    still_open = ace.is_open and expected in OPEN_ACE_STAGES | {None}
    if still_open and boond.closing and boond.closing != ace.target_close:
        gaps.append(Gap("close_date", boond.closing.isoformat(), _iso(ace.target_close)))
    if ace.is_open and not ace.monthly_spend:
        gaps.append(Gap("spend", None, None))
    if ace.is_open and (dormant(ace.updated, now) or dormant(boond.updated, now)):
        gaps.append(Gap("dormant", _iso(boond.updated), _iso(ace.updated)))
    return gaps


def _iso(value: date | None) -> str | None:
    return value.isoformat()[:10] if value else None


@dataclass(frozen=True)
class PairReview:
    ace: AceSide
    boond: BoondSide | None
    """Linked Boond opportunity; absent if the ACE opportunity is linked to nothing."""
    gaps: list[Gap]


async def state_labels(client: ToolCaller) -> dict[int, str]:
    """Labels of the Boond opportunity states, for display."""
    try:
        entries = json.loads(
            await call(
                client, "boond_application_dictionary", {"dictionaryType": STATES_DICTIONARY}
            )
        )
    except (BoondReadError, json.JSONDecodeError):
        return {}
    return {
        int(entry["id"]): str(entry.get("value", ""))
        for entry in entries
        if isinstance(entry, dict) and str(entry.get("id", "")).isdigit()
    }


async def review_pipeline(
    reader: PartnerCentralReader,
    store: MappingStore,
    client: ToolCaller,
    now: datetime,
    states: Mapping[int, str],
) -> list[PairReview]:
    """Each ACE opportunity in the catalog, with its linked Boond opportunity and its gaps.

    An ACE opportunity without a link is compared to nothing: only its dormancy counts.
    """
    summaries = await asyncio.to_thread(reader.list_opportunities)
    reviews = []
    for summary in summaries:
        ace = AceSide.from_summary(summary)
        links = await asyncio.to_thread(store.links_of, ace.ref)
        linked = [link.boond for link in links if link.boond.kind == "opportunity"]
        if not linked:
            gaps = (
                [Gap("dormant", None, _iso(ace.updated))]
                if ace.is_open and dormant(ace.updated, now)
                else []
            )
            reviews.append(PairReview(ace, None, gaps))
            continue
        try:
            data = await read_record(client, "boond_opportunities_information", linked[0].id)
        except BoondReadError:
            reviews.append(PairReview(ace, None, [Gap("boond_unreadable", linked[0].key, None)]))
            continue
        boond = BoondSide.from_record(linked[0], data, states)
        reviews.append(PairReview(ace, boond, compare(boond, ace, now)))
    return reviews
