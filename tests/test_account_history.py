"""Status of each account over time: dates, changes of the week, dry run."""

import asyncio
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any, cast

from boond_fakes import FakeBoond

from boond_partner_central.account_history import (
    ABSENT,
    StatusHistory,
    StatusRecord,
    follow,
    transitions,
)
from boond_partner_central.account_map import Account, AccountMap, Status, StatusChange
from boond_partner_central.account_report import render
from boond_partner_central.account_sources import Sources
from boond_partner_central.mappings import MappingStore, Ref, boond

if TYPE_CHECKING:
    from types_boto3_dynamodb.service_resource import Table

DAY = date(2027, 1, 4)
ALTIPLANO, BRISACH = boond("company", 7540), boond("company", 7541)
NAMES = {ALTIPLANO: "Altiplano Énergie", BRISACH: "Brisach Santé"}


def a_map(on: date, statuses: dict[Ref, Status]) -> AccountMap:
    accounts = tuple(Account(c, NAMES[c], status, "Suivre") for c, status in statuses.items())
    return AccountMap(accounts, None, "Sandbox", on)


def boond_api() -> FakeBoond:
    api = FakeBoond()
    for company, name in NAMES.items():
        api.company(int(company.id), name=name)
    return api


def run(table: "Table", found: AccountMap, *, record: bool = True, api: Any = None) -> AccountMap:
    sources = Sources(api or boond_api(), cast(Any, None), MappingStore(table))
    return asyncio.run(follow(sources, found, record=record))


def test_the_first_map_is_the_starting_point_not_a_change(table: "Table") -> None:
    found = run(table, a_map(DAY, {ALTIPLANO: Status.TO_REGISTER}))
    assert found.status_changes == ()
    assert found.accounts[0].since == "2027-01-04"
    assert "Aucun changement." in render(found)
    assert StatusHistory(table).all() == {
        ALTIPLANO: StatusRecord(ALTIPLANO, "to_register", "2027-01-04")
    }


def test_a_change_is_dated_and_listed_for_a_week(table: "Table") -> None:
    run(table, a_map(DAY, {ALTIPLANO: Status.TO_REGISTER}))
    later = DAY + timedelta(days=3)
    now = {ALTIPLANO: Status.ACTIVE_CO_SELL, BRISACH: Status.NO_SIGNAL}
    found = run(table, a_map(later, now))
    assert found.status_changes == (
        StatusChange(
            ALTIPLANO, "Altiplano Énergie", "Opportunité à déclarer", "Co-sell actif", later
        ),
        StatusChange(BRISACH, "Brisach Santé", "Hors de la carte", "Pas de signal", later),
    )
    assert "- **Altiplano Énergie**, le 07/01 : Opportunité à déclarer → Co-sell actif" in render(
        found
    )
    assert found.as_dict()["status_changes"][0]["on"] == "2027-01-07"

    same = run(table, a_map(later + timedelta(days=7), now))
    assert [account.since for account in same.accounts] == ["2027-01-07", "2027-01-07"]
    assert len(same.status_changes) == 2
    assert run(table, a_map(later + timedelta(days=8), now)).status_changes == ()


def test_a_company_may_leave_the_map_and_come_back(table: "Table") -> None:
    run(table, a_map(DAY, {ALTIPLANO: Status.TO_REGISTER, BRISACH: Status.NO_SIGNAL}))
    gone = run(table, a_map(DAY + timedelta(days=1), {ALTIPLANO: Status.TO_REGISTER}))
    (change,) = gone.status_changes
    assert (change.name, change.after) == ("Brisach Santé", "Hors de la carte")
    back = run(
        table,
        a_map(DAY + timedelta(days=2), {ALTIPLANO: Status.TO_REGISTER, BRISACH: Status.NO_SIGNAL}),
    )
    (change,) = back.status_changes
    assert (change.before, change.after) == ("Hors de la carte", "Pas de signal")


def test_a_company_deleted_from_boond_is_left_out_of_the_changes(table: "Table") -> None:
    run(table, a_map(DAY, {ALTIPLANO: Status.TO_REGISTER, BRISACH: Status.NO_SIGNAL}))
    api = boond_api()
    del api.companies["7541"]
    later = a_map(DAY + timedelta(days=1), {ALTIPLANO: Status.TO_REGISTER})
    assert run(table, later, api=api).status_changes == ()


def test_a_dry_run_sees_the_changes_without_recording_them(table: "Table") -> None:
    run(table, a_map(DAY, {ALTIPLANO: Status.TO_REGISTER}))
    before = table.scan()["Items"]
    later = a_map(DAY + timedelta(days=1), {ALTIPLANO: Status.ACTIVE_CO_SELL})
    assert len(run(table, later, record=False).status_changes) == 1
    assert table.scan()["Items"] == before


def test_the_table_keeps_no_name(table: "Table") -> None:
    run(table, a_map(DAY, {ALTIPLANO: Status.TO_REGISTER}))
    (item,) = table.scan()["Items"]
    assert set(item) == {"pk", "sk", "account_status", "since", "recorded_at"}


def test_two_runs_do_not_record_the_same_change_twice(table: "Table") -> None:
    history = StatusHistory(table)
    record = StatusRecord(ALTIPLANO, "to_register", "2027-01-04")
    assert history.save(record, None)
    assert not history.save(record, None)
    moved = transitions({ALTIPLANO: record}, {}, DAY)[ALTIPLANO]
    assert moved.status == ABSENT and history.save(moved, record)
    assert not history.save(moved, record)
