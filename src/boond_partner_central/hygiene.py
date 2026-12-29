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
- **spend**: ACE has no estimated AWS spend while the opportunity is open;
- **amount**: the Boond amount and the ACE spend are not of the same order of
    magnitude. They do not measure the same thing (services in Boond, monthly AWS
    consumption in ACE), so only their scale is compared: the Boond amount against
    ``SPEND_MONTHS`` months of ACE spend, with no currency conversion (a euro and a
    dollar are of the same order), and a gap only beyond ``Settings.amount_ratio``
    times. Nothing is reported if either amount is missing or in another currency.
    This gap is information: no fix is derived from it.

An open opportunity is **dormant** when it has not changed for
``DORMANT_AFTER``, on either side. One that AWS rejected keeps an open stage in ACE:
without a Boond link, it is over and nothing is reported about it.
"""

import asyncio
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final

from boond_partner_central.boond_records import (
    BoondReadError,
    attribute,
    call,
    read_record,
    related,
)
from boond_partner_central.mappings import MappingStore, Ref, boond, partner_central
from boond_partner_central.partner_central_reader import PartnerCentralReader
from boond_partner_central.review_queue import ToolCaller
from boond_partner_central.scope import Perimeter
from boond_partner_central.settings import Settings

DORMANT_AFTER: Final = timedelta(days=30)
"""Inactivity threshold: an open opportunity unchanged for this long is dormant."""

OPEN_ACE_STAGES: Final = frozenset(
    {"Prospect", "Qualified", "Technical Validation", "Business Validation", "Committed"}
)

REJECTED: Final = "Rejected"
"""ACE review status of an opportunity refused by AWS; its stage stays as it was."""

STATES_DICTIONARY: Final = "setting.state.opportunity"
CURRENCY_DICTIONARY: Final = "setting.currency"

SPEND_MONTHS: Final = 12
"""Months of ACE spend compared with a Boond amount."""
COMPARABLE_CURRENCIES: Final = frozenset({"EUR", "USD"})
"""Currencies of the same order of magnitude, compared with no conversion."""


def _day(value: str | None) -> date | None:
    return date.fromisoformat(value[:10]) if value else None


def _amount(value: str) -> float | None:
    try:
        return float(value) or None
    except ValueError:
        return None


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
    currency: str | None = None
    """Currency of the spend; none if it is missing or if there are several."""
    rejected: bool = False
    """Refused by AWS, whatever the stage."""

    @classmethod
    def from_summary(cls, summary: Mapping[str, Any]) -> "AceSide":
        """ACE side of a ``ListOpportunities`` summary."""
        life_cycle = summary.get("LifeCycle") or {}
        spends = (summary.get("Project") or {}).get("ExpectedCustomerSpend") or []
        currencies = {str(spend.get("CurrencyCode") or "") for spend in spends}
        amounts = [float(spend["Amount"]) for spend in spends if spend.get("Amount")]
        return cls(
            ref=partner_central("opportunity", summary["Id"]),
            stage=life_cycle.get("Stage"),
            target_close=_day(life_cycle.get("TargetCloseDate")),
            monthly_spend=sum(amounts) if amounts else None,
            updated=_instant(summary.get("LastModifiedDate")),
            currency=(currencies.pop() or None) if len(currencies) == 1 else None,
            rejected=life_cycle.get("ReviewStatus") == REJECTED,
        )

    @property
    def is_open(self) -> bool:
        return self.stage in OPEN_ACE_STAGES

    def is_active(self, *, linked: bool) -> bool:
        """Open, and still worth following: a rejected one only if Boond holds it (``linked``)."""
        return self.is_open and (linked or not self.rejected)


@dataclass(frozen=True)
class BoondSide:
    ref: Ref
    state: int | None
    closing: date | None
    updated: datetime | None

    ace_stage: str | None
    """ACE stage matching the Boond state; none for a state outside co-sell."""
    amount: float | None = None
    """Estimated turnover, excluding tax."""
    currency: str | None = None
    """ISO code of ``amount``; none if it is not known: the amount is then not compared."""
    title: str = ""
    manager: Ref | None = None
    """Resource in charge of the opportunity."""

    @classmethod
    def from_record(
        cls,
        ref: Ref,
        data: Mapping[str, Any],
        states: Mapping[int, str],
        currencies: Mapping[str, str] | None = None,
    ) -> "BoondSide":
        """Boond side of a ``boond_opportunities_information`` view.

        ``states`` gives the ACE stage of each Boond state (``Settings.boond_states``),
        ``currencies`` the ISO code of each Boond currency (``currency_codes``).
        """
        manager = related(data, "mainManager")
        raw = attribute(data, "state")
        state = int(raw) if raw.lstrip("-").isdigit() else None
        return cls(
            ref=ref,
            state=state,
            closing=_day(attribute(data, "closingDate")),
            updated=_instant(attribute(data, "updateDate")),
            ace_stage=None if state is None else states.get(state),
            amount=_amount(attribute(data, "turnoverEstimatedExcludingTax")),
            currency=(currencies or {}).get(attribute(data, "currency")),
            title=attribute(data, "title"),
            manager=boond("resource", manager) if manager else None,
        )


@dataclass(frozen=True)
class Gap:
    kind: str
    """``stage``, ``close_date``, ``spend``, ``amount``, ``dormant`` or ``boond_unreadable``."""
    boond: str | None
    ace: str | None


def dormant(updated: datetime | None, now: datetime) -> bool:
    return updated is not None and now - updated > DORMANT_AFTER


def amount_gap(boond: BoondSide, ace: AceSide, ratio: float) -> Gap | None:
    """Gap of order of magnitude between both amounts; none if they cannot be compared."""
    if not ratio or not boond.amount or not ace.monthly_spend:
        return None
    if not {boond.currency, ace.currency} <= COMPARABLE_CURRENCIES:
        return None
    spend = ace.monthly_spend * SPEND_MONTHS
    if max(boond.amount, spend) <= ratio * min(boond.amount, spend):
        return None
    return Gap(
        "amount",
        f"{boond.amount:.0f} {boond.currency}",
        f"{ace.monthly_spend:.0f} {ace.currency} par mois, "
        f"soit {spend:.0f} {ace.currency} sur {SPEND_MONTHS} mois",
    )


def compare(boond: BoondSide, ace: AceSide, now: datetime, amount_ratio: float = 0) -> list[Gap]:
    """Gaps between a Boond opportunity and the ACE opportunity linked to it.

    ``amount_ratio``: see ``Settings.amount_ratio``; by default, amounts are not compared.
    """
    gaps = []
    expected = boond.ace_stage
    if expected is not None and expected != ace.stage:
        gaps.append(Gap("stage", expected, ace.stage))
    still_open = ace.is_open and expected in OPEN_ACE_STAGES | {None}
    if still_open and boond.closing and boond.closing != ace.target_close:
        gaps.append(Gap("close_date", boond.closing.isoformat(), _iso(ace.target_close)))
    if ace.is_open and not ace.monthly_spend:
        gaps.append(Gap("spend", None, None))
    amount = amount_gap(boond, ace, amount_ratio) if still_open else None
    if amount is not None:
        gaps.append(amount)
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


async def _dictionary(client: ToolCaller, name: str, value: str) -> dict[str, str]:
    """``value`` of each entry of a Boond dictionary, by ID; empty if it cannot be read."""
    try:
        entries = json.loads(
            await call(client, "boond_application_dictionary", {"dictionaryType": name})
        )
    except (BoondReadError, json.JSONDecodeError):
        return {}
    return {
        str(entry["id"]): str(entry.get(value) or "")
        for entry in entries
        if isinstance(entry, dict) and str(entry.get("id", "")).isdigit()
    }


async def state_labels(client: ToolCaller) -> dict[int, str]:
    """Labels of the Boond opportunity states, for display."""
    found = await _dictionary(client, STATES_DICTIONARY, "value")
    return {int(ident): label for ident, label in found.items()}


async def currency_codes(client: ToolCaller) -> dict[str, str]:
    """ISO code of each Boond currency; empty (no amount compared) if it cannot be read."""
    return await _dictionary(client, CURRENCY_DICTIONARY, "iso")


async def review_pipeline(
    reader: PartnerCentralReader,
    store: MappingStore,
    client: ToolCaller,
    now: datetime,
    settings: Settings,
) -> list[PairReview]:
    """Each ACE opportunity in the catalog, with its linked Boond opportunity and its gaps.

    An ACE opportunity without a link is compared to nothing: only its dormancy counts. One
    linked to a Boond opportunity outside ``Settings.scope`` is left out.
    """
    perimeter = Perimeter(client, settings.scope)
    summaries = await asyncio.to_thread(reader.list_opportunities)
    currencies = await currency_codes(client) if settings.amount_ratio else {}
    reviews = []
    for summary in summaries:
        ace = AceSide.from_summary(summary)
        links = await asyncio.to_thread(store.links_of, ace.ref)
        linked = [link.boond for link in links if link.boond.kind == "opportunity"]
        if not linked:
            gaps = (
                [Gap("dormant", None, _iso(ace.updated))]
                if ace.is_active(linked=False) and dormant(ace.updated, now)
                else []
            )
            reviews.append(PairReview(ace, None, gaps))
            continue
        if not await perimeter.contains(linked[0]):
            continue
        try:
            data = await read_record(client, "boond_opportunities_information", linked[0].id)
        except BoondReadError:
            reviews.append(PairReview(ace, None, [Gap("boond_unreadable", linked[0].key, None)]))
            continue
        side = BoondSide.from_record(linked[0], data, settings.boond_states, currencies)
        reviews.append(PairReview(ace, side, compare(side, ace, now, settings.amount_ratio)))
    return reviews
