"""Pipeline hygiene: Boond ↔ ACE gaps and dormant opportunities."""

import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from boond_fakes import FakeBoond
from partner import BOOND_STATES, SETTINGS

from boond_partner_central.hygiene import (
    AceSide,
    BoondSide,
    Gap,
    compare,
    currency_codes,
    review_pipeline,
    state_labels,
)
from boond_partner_central.mappings import Action, MappingStore, Subject, boond, partner_central
from boond_partner_central.settings import Scope

if TYPE_CHECKING:
    from types_boto3_dynamodb.service_resource import Table

NOW = datetime(2026, 12, 18, 9, tzinfo=UTC)
RECENT = NOW - timedelta(days=3)
OLD = NOW - timedelta(days=45)


def ace(
    stage: str = "Qualified",
    close: str | None = "2027-02-15",
    spend: float | None = 5000.0,
    updated: datetime = RECENT,
) -> AceSide:
    return AceSide(
        partner_central("opportunity", "O1"),
        stage,
        date.fromisoformat(close) if close else None,
        spend,
        updated,
    )


def boond_side(
    state: int | None = 28, closing: str | None = "2027-02-15", updated: datetime | None = RECENT
) -> BoondSide:
    return BoondSide(
        boond("opportunity", 7),
        state,
        date.fromisoformat(closing) if closing else None,
        updated,
        None if state is None else BOOND_STATES.get(state),
    )


def test_every_mapped_state_targets_a_real_ace_stage() -> None:
    stages = {"Prospect", "Qualified", "Technical Validation", "Business Validation"}
    stages |= {"Committed", "Launched", "Closed Lost"}
    assert set(BOOND_STATES.values()) == stages


def test_a_matching_pair_has_no_gap() -> None:
    assert compare(boond_side(), ace(), NOW) == []


def test_stage_close_date_and_spend_gaps() -> None:
    gaps = compare(boond_side(state=11, closing="2027-03-01"), ace(spend=None), NOW)
    assert gaps == [
        Gap("stage", "Business Validation", "Qualified"),
        Gap("close_date", "2027-03-01", "2027-02-15"),
        Gap("spend", None, None),
    ]


def test_states_outside_co_sell_and_closed_deals_are_not_compared() -> None:
    # "Push CV" (25) has no ACE stage; a deal won on both sides no longer has a
    # date to track.
    assert compare(boond_side(state=25, closing=None), ace(), NOW) == []
    assert compare(boond_side(state=None), ace(), NOW) == []
    won = compare(
        boond_side(state=24, closing="2026-01-01", updated=OLD),
        ace("Launched", spend=None, updated=OLD),
        NOW,
    )
    assert won == []


def test_a_deal_won_in_boond_but_open_in_ace_is_a_stage_gap_only() -> None:
    gaps = compare(boond_side(state=24, closing="2026-11-30"), ace(), NOW)
    assert gaps == [Gap("stage", "Launched", "Qualified")]


def test_an_open_pair_untouched_for_a_month_is_dormant() -> None:
    assert compare(boond_side(updated=OLD), ace(), NOW) == [
        Gap("dormant", OLD.date().isoformat(), RECENT.date().isoformat())
    ]
    assert compare(boond_side(updated=None), ace(updated=OLD), NOW) == [
        Gap("dormant", None, OLD.date().isoformat())
    ]


def test_ace_side_is_read_from_a_list_summary() -> None:
    summary = {
        "Id": "O9",
        "LastModifiedDate": NOW,
        "LifeCycle": {"Stage": "Prospect", "TargetCloseDate": "2027-01-31"},
        "Project": {
            "ExpectedCustomerSpend": [{"Amount": "1200"}, {"Amount": "300.5"}, {"Amount": ""}]
        },
    }
    side = AceSide.from_summary(summary)
    assert side == AceSide(
        partner_central("opportunity", "O9"), "Prospect", date(2027, 1, 31), 1500.5, NOW
    )
    bare = AceSide.from_summary({"Id": "O8", "LastModifiedDate": "2026-12-01T10:00:00"})
    assert bare.monthly_spend is None and bare.target_close is None and not bare.is_open
    assert bare.updated == datetime(2026, 12, 1, 10, tzinfo=UTC)


def test_boond_side_is_read_from_the_information_view() -> None:
    ref = boond("opportunity", 7)
    data = {
        "attributes": {
            "state": 9,
            "closingDate": "2027-02-15",
            "updateDate": "2026-12-01T10:00:00+0100",
        }
    }
    side = BoondSide.from_record(ref, data, BOOND_STATES)
    assert side.state == 9 and side.ace_stage == "Technical Validation"
    assert side.closing == date(2027, 2, 15)
    assert side.updated == datetime(2026, 12, 1, 9, tzinfo=UTC)
    empty = BoondSide.from_record(
        ref, {"attributes": {"state": "", "closingDate": None}}, BOOND_STATES
    )
    assert empty == BoondSide(ref, None, None, None, None)


class FakeReader:
    def __init__(self, *summaries: dict[str, Any]) -> None:
        self.summaries = list(summaries)

    def list_opportunities(
        self, life_cycle_stages: Any = None, limit: Any = None
    ) -> list[dict[str, Any]]:
        return self.summaries


def summary(ident: str, stage: str, updated: datetime, close: str = "2027-02-15") -> dict[str, Any]:
    return {
        "Id": ident,
        "LastModifiedDate": updated,
        "LifeCycle": {"Stage": stage, "TargetCloseDate": close},
        "Project": {"ExpectedCustomerSpend": [{"Amount": "5000"}]},
    }


def link(store: MappingStore, boond_id: int, ace_id: str) -> None:
    subject = Subject(boond("opportunity", boond_id), Action.OPPORTUNITY_TO_ACE)
    target = partner_central("opportunity", ace_id)
    store.propose(subject, "v1", target=target)
    store.validate(subject, "v1", "boond:action:1")
    store.mark_written(subject, "v1", target)


def test_review_leaves_out_the_opportunities_out_of_scope(table: "Table") -> None:
    store, boond_api = MappingStore(table), FakeBoond()
    for ident, ace, manager in ((2987, "O1", 10), (2988, "O2", 11)):
        link(store, ident, ace)
        boond_api.opportunity_details(ident, state=11, updateDate=RECENT.isoformat())
        boond_api.opportunities[str(ident)] = {"title": "", "tools": [], "manager": manager}
    reader = FakeReader(
        summary("O1", "Qualified", RECENT),
        summary("O2", "Qualified", RECENT),
        summary("O3", "Prospect", OLD),
    )
    settings = replace(SETTINGS, scope=Scope(managers=(10,)))
    reviews = asyncio.run(review_pipeline(reader, store, boond_api, NOW, settings))  # type: ignore[arg-type]
    assert [review.ace.ref.id for review in reviews] == ["O1", "O3"]


def test_review_compares_linked_pairs_and_flags_dormant_unlinked_ones(table: "Table") -> None:
    store = MappingStore(table)
    link(store, 2987, "O1")
    link(store, 2999, "O4")
    boond_api = FakeBoond()
    boond_api.opportunity_details(
        2987, state=11, closingDate="2027-02-15", updateDate=RECENT.isoformat()
    )
    reader = FakeReader(
        summary("O1", "Qualified", RECENT),
        summary("O2", "Prospect", OLD),
        summary("O3", "Prospect", RECENT),
        summary("O4", "Prospect", RECENT),
    )
    reviews = asyncio.run(review_pipeline(reader, store, boond_api, NOW, SETTINGS))  # type: ignore[arg-type]
    linked, dormant, fresh, unreadable = reviews
    assert linked.boond is not None and linked.boond.ref == boond("opportunity", 2987)
    assert linked.gaps == [Gap("stage", "Business Validation", "Qualified")]
    assert dormant.boond is None and dormant.gaps == [Gap("dormant", None, OLD.date().isoformat())]
    assert fresh.gaps == []
    assert unreadable.boond is None and unreadable.gaps == [
        Gap("boond_unreadable", "boond#opportunity#2999", None)
    ]


def test_a_rejected_opportunity_is_followed_only_if_linked(table: "Table") -> None:
    store = MappingStore(table)
    link(store, 2987, "O1")
    boond_api = FakeBoond()
    boond_api.opportunity_details(
        2987, state=11, closingDate="2027-02-15", updateDate=RECENT.isoformat()
    )
    rejected = [summary("O1", "Qualified", RECENT), summary("O2", "Prospect", OLD)]
    for one in rejected:
        one["LifeCycle"]["ReviewStatus"] = "Rejected"
    reviews = asyncio.run(
        review_pipeline(FakeReader(*rejected), store, boond_api, NOW, SETTINGS)  # type: ignore[arg-type]
    )
    assert [review.gaps for review in reviews] == [
        [Gap("stage", "Business Validation", "Qualified")],
        [],
    ]


def test_state_labels_come_from_the_boond_dictionary() -> None:
    boond_api = FakeBoond()
    assert asyncio.run(state_labels(boond_api))[28] == "2a. Qualified lead (Piste qualifiée)"
    boond_api.states = [{"id": "x", "value": "?"}, "texte"]  # type: ignore[list-item]
    assert asyncio.run(state_labels(boond_api)) == {}
    boond_api.errors["boond_application_dictionary"] = "BoondManager API 503"
    assert asyncio.run(state_labels(boond_api)) == {}


# ---- Amounts: order of magnitude only ----


@pytest.mark.parametrize(
    ("amount", "currency", "spend", "ace_currency", "found"),
    [
        (120_000, "EUR", 5000, "USD", False),  # 60,000 over twelve months
        (600_000, "EUR", 5000, "USD", False),  # exactly ten times
        (700_000, "EUR", 5000, "USD", True),
        (5_000, "USD", 5000, "USD", True),  # ACE is the larger one
        (700_000, "MAD", 5000, "USD", False),  # another currency
        (700_000, None, 5000, "USD", False),
        (700_000, "EUR", 5000, None, False),
        (None, "EUR", 5000, "USD", False),
    ],
)
def test_only_amounts_of_another_order_of_magnitude_are_a_gap(
    amount: float | None, currency: str | None, spend: float, ace_currency: str | None, found: bool
) -> None:
    ours = replace(boond_side(), amount=amount, currency=currency)
    theirs = replace(ace(spend=spend), currency=ace_currency)
    kinds = [gap.kind for gap in compare(ours, theirs, NOW, 10)]
    assert kinds == (["amount"] if found else [])
    assert compare(ours, theirs, NOW) == []  # not compared by default


def test_an_amount_gap_gives_both_amounts() -> None:
    ours = replace(boond_side(), amount=700_000, currency="EUR")
    (gap,) = compare(ours, replace(ace(), currency="USD"), NOW, 10)
    assert gap == Gap("amount", "700000 EUR", "5000 USD par mois, soit 60000 USD sur 12 mois")


def test_amounts_of_a_closed_deal_or_without_spend_are_not_compared() -> None:
    ours = replace(boond_side(state=24, closing=None), amount=700_000, currency="EUR")
    assert compare(ours, replace(ace("Launched"), currency="USD"), NOW, 10) == []
    without = replace(ace(spend=None), currency="USD")
    kinds = [gap.kind for gap in compare(replace(ours, ace_stage="Qualified"), without, NOW, 10)]
    assert kinds == ["spend"]


def test_the_spend_currency_must_be_the_same_on_every_line() -> None:
    def side(*codes: str) -> AceSide:
        spends = [{"Amount": "10", "CurrencyCode": code} for code in codes]
        return AceSide.from_summary({"Id": "O1", "Project": {"ExpectedCustomerSpend": spends}})

    assert side("USD", "USD").currency == "USD"
    assert side("USD", "EUR").currency is None
    assert side().currency is None


def test_the_review_reads_the_boond_currency_and_manager(table: "Table") -> None:
    store = MappingStore(table)
    link(store, 2987, "O1")
    boond_api = FakeBoond()
    boond_api.opportunity_details(
        2987,
        title="Migration",
        state=28,
        closingDate="2027-02-15",
        updateDate=RECENT.isoformat(),
        turnoverEstimatedExcludingTax=900_000,
        currency=0,
    )
    boond_api.relations["2987"]["mainManager"] = "12"
    one = summary("O1", "Qualified", RECENT)
    one["Project"] = {"ExpectedCustomerSpend": [{"Amount": "1000", "CurrencyCode": "USD"}]}
    reader: Any = FakeReader(one)
    (review,) = asyncio.run(review_pipeline(reader, store, boond_api, NOW, SETTINGS))
    assert [gap.kind for gap in review.gaps] == ["amount"]
    assert review.boond is not None
    assert (review.boond.title, review.boond.manager) == ("Migration", boond("resource", 12))
    off = replace(SETTINGS, amount_ratio=0)
    (review,) = asyncio.run(review_pipeline(reader, store, boond_api, NOW, off))
    assert review.gaps == []


def test_unreadable_currencies_compare_no_amount() -> None:
    boond_api = FakeBoond()
    assert asyncio.run(currency_codes(boond_api)) == {"0": "EUR", "1": "USD", "3": "MAD"}
    boond_api.errors["boond_application_dictionary"] = "BoondManager API 503"
    assert asyncio.run(currency_codes(boond_api)) == {}
