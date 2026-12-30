"""AWS enrichment noted in Boond, then its changes: fictitious companies."""

import asyncio
import html
from dataclasses import replace
from datetime import UTC, date, datetime, tzinfo
from typing import TYPE_CHECKING, Any

import pytest
from account_fakes import customer_account, enrichment
from boond_fakes import FakeBoond
from botocore.exceptions import ClientError
from lead_fakes import FakeLeadReader, engagement, prospecting
from partner import DEMO_SETTINGS, SETTINGS

from boond_partner_central import enrichment_tracking
from boond_partner_central.account_sources import Sources
from boond_partner_central.enrichment_snapshots import (
    EnrichmentSnapshots,
    Reading,
    changes,
    fingerprint,
)
from boond_partner_central.enrichment_tracking import (
    Cosell,
    EnrichmentNotes,
    note_enrichment,
    recent_changes,
    summarize_customers,
)
from boond_partner_central.mappings import (
    Action,
    MappingStore,
    Ref,
    Subject,
    boond,
    partner_central,
)
from boond_partner_central.review_queue import BoondReviewQueue
from boond_partner_central.settings import Settings

if TYPE_CHECKING:
    from types_boto3_dynamodb.service_resource import Table

TODAY = date(2026, 12, 18)
VALIDATOR = boond("resource", 1)
ACCOUNT = partner_central("account", "cust-acc-1")
LATER = "2026-12-20T10:00:00+00:00"


class FixedClock(datetime):
    """The clock of the module, stopped on TODAY."""

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> "FixedClock":
        return cls(TODAY.year, TODAY.month, TODAY.day, tzinfo=tz or UTC)


@pytest.fixture(autouse=True)
def today(monkeypatch: pytest.MonkeyPatch) -> None:
    # `_today` itself is captured by a dataclass default: only its clock can be replaced.
    monkeypatch.setattr(enrichment_tracking, "datetime", FixedClock)


class Reader(FakeLeadReader):
    """Partner Central with customer accounts and leads."""

    catalog = "Sandbox"

    def __init__(self, *accounts: dict[str, Any], leads: tuple[dict[str, Any], ...] = ()) -> None:
        super().__init__(*leads)
        self.accounts = list(accounts)

    def list_customer_accounts(self) -> list[dict[str, Any]]:
        return sorted(self.accounts, key=lambda item: item["LastModifiedDate"])


def run(
    api: FakeBoond,
    reader: Reader,
    table: "Table",
    *,
    settings: Settings = SETTINGS,
    validator: Ref | None = VALIDATOR,
    max_notes: int = 100,
    cosell: dict[Ref, Cosell] | None = None,
) -> EnrichmentNotes:
    store = MappingStore(table)
    queue = BoondReviewQueue(api)
    limited = replace(settings, enrichment_notes_per_run=max_notes)
    if cosell is not None:
        sources = Sources(api, reader, store)  # type: ignore[arg-type]
        return asyncio.run(summarize_customers(sources, queue, limited, validator, cosell))
    return asyncio.run(
        note_enrichment(store, queue, reader, limited, validator)  # type: ignore[arg-type]
    )


def notes(api: FakeBoond) -> list[str]:
    """Text of the notes posted, one line per ``<br>``."""
    return [
        html.unescape(a["arguments"]["text"]).replace("<br>", "\n") for a in api.actions.values()
    ]


def test_the_first_enrichment_of_an_account_is_noted_on_its_company(table: "Table") -> None:
    api = FakeBoond()
    aws = enrichment(planning="QUALIFIED", solution="HIGH")
    reader = Reader(customer_account(aws=aws))

    done = run(api, reader, table)

    assert done.first == ["pc#account#cust-acc-1"]
    (action,) = api.actions.values()
    assert action["arguments"]["contactId"] == "2999"
    assert action["arguments"]["companyId"] == "7540"
    assert action["flags"] == set()  # nothing to decide
    assert notes(api)[0].splitlines() == [
        "Co-sell AWS · enrichissement AWS au 18/12/2026",
        "Société Boond 7540 · compte client Partner Central cust-acc-1.",
        "Statut AWS : client reconnu par AWS",
        "Plan de compte avec AWS : éligible",
        "Scores AWS : solution High",
        "Catégorie de solution : Data & Analytics",
        "Profil du compte : Manufacturing, PME",
        "Zone AWS : Europe, Moyen-Orient et Afrique, France",
        "AWS juge ce compte prometteur (éligible au plan de compte avec AWS, score de solution "
        "High) : une piste de co-sell à ouvrir.",
        "",
        "Note de Boond Co-sell Copilot, sans décision à prendre : rien n'est écrit dans "
        "Partner Central.",
    ]


def test_a_note_is_posted_again_only_when_the_enrichment_changes(table: "Table") -> None:
    api = FakeBoond()
    reader = Reader(customer_account())
    run(api, reader, table)

    again = run(api, reader, table)
    assert again.noted == 0 and again.unchanged == 1

    reader.accounts = [
        customer_account(
            modified=LATER,
            aws=enrichment(solution="HIGH", programs=("Partner Greenfield Program (PGP)",)),
        )
    ]
    changed = run(api, reader, table)

    assert changed.changed == ["pc#account#cust-acc-1"]
    assert notes(api)[-1].splitlines()[:5] == [
        "Co-sell AWS · évolution de l'enrichissement AWS au 18/12/2026",
        "Société Boond 7540 · compte client Partner Central cust-acc-1.",
        "Score de solution : Medium → High",
        "Nouveau programme éligible : Partner Greenfield Program (PGP)",
        "",
    ]
    assert len(api.actions) == 2


def test_accounts_still_matched_or_without_boond_company_wait(table: "Table") -> None:
    api = FakeBoond()
    reader = Reader(
        customer_account("cust-acc-1", status="PENDING"),
        customer_account("cust-acc-2", partner_id="CRM-42"),
        customer_account("cust-acc-3", partner_id="BOOND-CSOC7541", status="NO_MATCH_FOUND"),
    )

    done = run(api, reader, table)

    assert (done.pending, done.unlinked, done.unknown, done.first) == (1, 1, 1, [])
    assert not api.actions  # the unknown customer is listed in the account map


def test_the_summary_tells_the_cosell_and_changes_with_its_opportunities(table: "Table") -> None:
    api = FakeBoond()
    reader = Reader(customer_account(aws=enrichment(solution="HIGH")))
    company = boond("company", 7540)
    before = {company: Cosell(("O1 (Prospect)",), ("eng-1",), "Suivre l'opportunité ACE O1")}

    assert run(api, reader, table, cosell=before).first == ["pc#account#cust-acc-1"]
    lines = notes(api)[0].splitlines()
    assert lines[0] == "Co-sell AWS · ce qu'AWS sait de ce client au 18/12/2026"
    assert lines[2] == "Client : Altiplano Énergie"
    assert "Opportunités AWS en cours : O1 (Prospect)" in lines
    assert "Prospects AWS liés : eng-1" in lines
    assert "Prochaine étape conseillée : Suivre l'opportunité ACE O1." in lines
    # The next step and the leads alone change nothing: no second summary.
    same = {company: Cosell(("O1 (Prospect)",), (), "Autre étape")}
    assert run(api, reader, table, cosell=same).unchanged == 1

    after = {company: Cosell(("O1 (Qualified)",))}
    assert run(api, reader, table, cosell=after).changed == ["pc#account#cust-acc-1"]
    lines = notes(api)[1].splitlines()
    assert lines[0] == "Co-sell AWS · ce qu'AWS sait de ce client, mis à jour le 18/12/2026"
    assert "Opportunités AWS en cours : O1 (Prospect) → O1 (Qualified)" in lines
    # Without any opportunity left, and nothing else known, the summary is still posted.
    assert run(api, reader, table, cosell={}).changed == ["pc#account#cust-acc-1"]


def test_a_company_with_two_accounts_gets_one_summary(table: "Table") -> None:
    api = FakeBoond()
    unknown = customer_account("cust-acc-0", status="NO_MATCH_FOUND")
    reader = Reader(unknown, customer_account("cust-acc-1"), customer_account("cust-acc-2"))

    done = run(api, reader, table, cosell={})

    assert (done.first, done.secondary) == (["pc#account#cust-acc-1"], 2)
    assert run(api, reader, table, cosell={}).unchanged == 1


def test_an_account_linked_in_the_table_is_noted_on_that_company(table: "Table") -> None:
    api = FakeBoond()
    store = MappingStore(table)
    subject = Subject(boond("company", 7540), Action.ACCOUNT_MAPPING)
    store.propose(subject, "v1", target=partner_central("account", "cust-acc-2"))
    store.validate(subject, "v1", "boond:action:9")
    store.mark_written(subject, "v1", partner_central("account", "cust-acc-2"))

    done = run(api, Reader(customer_account("cust-acc-2", partner_id="CRM-42")), table)

    assert done.first == ["pc#account#cust-acc-2"]


def test_with_a_scope_flag_only_its_companies_get_notes(table: "Table") -> None:
    api = FakeBoond()
    api.company(7540, name="Altiplano Énergie", flags=[3])
    api.company(9000, name="Société Réelle SA")
    reader = Reader(
        customer_account("cust-acc-1"),
        customer_account("cust-acc-2", partner_id="BOOND-CSOC9000"),
    )

    done = run(api, reader, table, settings=DEMO_SETTINGS)

    assert (done.first, done.unlinked) == (["pc#account#cust-acc-1"], 1)


def test_a_note_refused_by_boond_is_tried_again_by_the_next_run(
    table: "Table", monkeypatch: pytest.MonkeyPatch
) -> None:
    # The agent's role cannot delete from the table.
    monkeypatch.setattr(table, "delete_item", None, raising=False)
    api = FakeBoond()
    api.errors["boond_actions_create"] = "BoondManager API 500"
    second = customer_account("cust-acc-2", partner_id="BOOND-CSOC7541", modified=LATER)
    reader = Reader(customer_account(), second)

    failed = run(api, reader, table)

    assert failed.failed == ["pc#account#cust-acc-1", "pc#account#cust-acc-2"]
    assert EnrichmentSnapshots(table).get(ACCOUNT) is None  # the claim is undone
    assert EnrichmentSnapshots(table).all() == {}

    del api.errors["boond_actions_create"]
    retried = run(api, reader, table)

    assert retried.first == ["pc#account#cust-acc-1", "pc#account#cust-acc-2"]


def test_a_refused_change_note_keeps_the_previous_enrichment(table: "Table") -> None:
    api = FakeBoond()
    reader = Reader(customer_account())
    run(api, reader, table)
    before = EnrichmentSnapshots(table).get(ACCOUNT)
    api.errors["boond_actions_create"] = "BoondManager API 500"
    reader.accounts = [customer_account(modified=LATER, aws=enrichment(solution="HIGH"))]

    done = run(api, reader, table)

    assert done.failed == ["pc#account#cust-acc-1"]
    assert EnrichmentSnapshots(table).get(ACCOUNT) == before


def test_a_run_posts_at_most_max_notes_and_the_next_one_goes_on(table: "Table") -> None:
    api = FakeBoond()
    reader = Reader(
        customer_account("cust-acc-1"),
        customer_account("cust-acc-2", partner_id="BOOND-CSOC7541", modified=LATER),
    )

    first = run(api, reader, table, max_notes=1)

    assert (first.first, first.more) == (["pc#account#cust-acc-1"], True)
    second = run(api, reader, table, max_notes=1)
    assert second.first == ["pc#account#cust-acc-2"]


def test_a_company_without_contact_gets_its_note_on_the_validator(table: "Table") -> None:
    api = FakeBoond()
    reader = Reader(customer_account(partner_id="BOOND-CSOC7541"))

    run(api, reader, table)

    (action,) = api.actions.values()
    assert action["arguments"]["resourceId"] == "1"
    assert "Société Boond 7541" in notes(api)[0]
    nobody = run(
        FakeBoond(),
        Reader(customer_account("cust-acc-9", partner_id="BOOND-CSOC1")),
        table,
        validator=None,
    )
    assert nobody.failed == ["pc#account#cust-acc-9"]


def written_lead(table: "Table", lead: str = "eng-1", company: int = 7540) -> None:
    store = MappingStore(table)
    subject = Subject(partner_central("lead", lead), Action.LEAD_TO_BOOND)
    store.propose(subject, "v1")
    store.validate(subject, "v1", "boond:action:9")
    store.mark_written(subject, "v1", boond("company", company))


def test_a_written_lead_is_recorded_then_noted_when_its_enrichment_changes(
    table: "Table",
) -> None:
    api = FakeBoond()
    written_lead(table)
    lead = engagement(prospecting=prospecting(SolutionScore="Medium"))
    reader = Reader(leads=(lead, engagement("eng-2")))

    first = run(api, reader, table)
    assert (first.recorded, first.noted) == (1, 0)  # the lead note already holds it
    assert reader.reads == ["eng-1"]

    run(api, reader, table)
    assert reader.reads == ["eng-1"]  # not modified since: not read again

    reader.leads["eng-1"] = engagement(
        modified="2026-12-20T09:30:00+00:00", prospecting=prospecting(SolutionScore="Medium")
    )
    same = run(api, reader, table)
    assert (same.unchanged, same.noted) == (1, 0)

    reader.leads["eng-1"] = engagement(
        modified="2026-12-21T09:30:00+00:00",
        prospecting=prospecting(SolutionScore="High", programs=["Partner-Led Sales Motion"]),
    )
    changed = run(api, reader, table)

    assert changed.changed == ["pc#lead#eng-1"]
    lines = notes(api)[-1].splitlines()
    assert lines[1] == "Société Boond 7540 · lead Partner Central eng-1."
    assert lines[2:4] == [
        "Score de solution : Medium → High",
        "Nouveau programme éligible : Partner-Led Sales Motion",
    ]


def test_a_lead_outside_the_scope_flag_is_left_alone(table: "Table") -> None:
    api = FakeBoond()
    written_lead(table, company=9000)
    done = run(api, Reader(leads=(engagement(),)), table, settings=DEMO_SETTINGS)
    assert done.recorded == 0


def test_the_lead_pass_stops_at_max_notes(table: "Table") -> None:
    api = FakeBoond()
    written_lead(table)
    reader = Reader(leads=(engagement(prospecting=prospecting(SolutionScore="Medium")),))
    run(api, reader, table)  # recorded, no note
    reader.leads["eng-1"] = engagement(
        modified="2026-12-21T09:30:00+00:00", prospecting=prospecting(SolutionScore="High")
    )
    reader.accounts = [customer_account()]

    done = run(api, reader, table, max_notes=1)

    assert (done.first, done.changed, done.more) == (["pc#account#cust-acc-1"], [], True)
    assert run(api, reader, table, max_notes=1).changed == ["pc#lead#eng-1"]


def test_change_lines_name_old_and_new_values() -> None:
    before = {"status": "client inconnu d'AWS", "programs": ["A", "B"], "segment": ""}
    after = {"status": "client reconnu par AWS", "programs": ["B", "C"], "segment": "SMB"}
    assert changes(before, after) == [
        "Statut AWS : client inconnu d'AWS → client reconnu par AWS",
        "Segment : — → PME",
        "Nouveau programme éligible : C",
        "N'est plus éligible au programme : A",
    ]
    assert fingerprint({"a": 1, "b": 2}) == fingerprint({"b": 2, "a": 1})


def test_a_claim_on_a_stale_enrichment_is_refused(table: "Table") -> None:
    snapshots = EnrichmentSnapshots(table)
    company = boond("company", 7540)
    assert snapshots.claim(Reading(ACCOUNT, company, {"solution": "Medium"}, "v1"), None)
    stale = snapshots.get(ACCOUNT)
    assert snapshots.claim(Reading(ACCOUNT, company, {"solution": "High"}, "v2"), stale)
    assert not snapshots.claim(Reading(ACCOUNT, company, {"solution": "Low"}, "v3"), stale)
    assert not snapshots.claim(Reading(ACCOUNT, company, {"solution": "Low"}, "v3"), None)


def test_other_table_errors_are_raised() -> None:
    class Broken:
        def put_item(self, **kwargs: Any) -> None:
            raise ClientError(
                {"Error": {"Code": "ProvisionedThroughputExceededException"}}, "PutItem"
            )

    snapshots = EnrichmentSnapshots(Broken())  # type: ignore[arg-type]
    with pytest.raises(ClientError):
        snapshots.claim(Reading(ACCOUNT, boond("company", 1), {}, "v1"), None)


def test_recent_changes_list_the_notes_of_the_last_days(table: "Table") -> None:
    clock = iter(["2026-12-10T08:00:00+00:00", "2026-12-24T08:00:00+00:00"])
    snapshots = EnrichmentSnapshots(table, clock=lambda: next(clock))
    company = boond("company", 7540)
    other = partner_central("account", "cust-acc-2")
    snapshots.claim(Reading(other, company, {"solution": "Low"}, "v1"), None)  # 10/12: too old
    snapshots.claim(Reading(ACCOUNT, company, {"solution": "High"}, "v1"), None)
    store = MappingStore(table)

    (change,) = recent_changes(store, date(2026, 12, 19))

    assert (change.subject, change.what, change.on) == (
        ACCOUNT,
        "compte client cust-acc-1",
        "2026-12-24T08:00:00+00:00",
    )
    assert change.lines == ("Premier enrichissement AWS",)
    lead = partner_central("lead", "eng-1")
    first = EnrichmentSnapshots(table, clock=lambda: "2026-12-25T08:00:00+00:00")
    first.claim(Reading(lead, company, {"solution": "Low"}, "v1"), None)
    first.claim(Reading(lead, company, {"solution": "High"}, "v2"), first.get(lead))
    latest = recent_changes(store, date(2026, 12, 19))[0]
    assert (latest.what, latest.lines) == ("lead eng-1", ("Score de solution : Low → High",))


def test_recent_changes_follow_every_page(table: "Table") -> None:
    snapshots = EnrichmentSnapshots(table, clock=lambda: "2026-12-24T08:00:00+00:00")
    for n in range(3):
        snapshots.claim(
            Reading(partner_central("account", f"a{n}"), boond("company", n), {}, "v1"), None
        )
    pages = iter([1, 1, 1])
    original = table.query

    def small_pages(**kwargs: Any) -> Any:
        next(pages, None)
        return original(**kwargs, Limit=1)

    table.query = small_pages  # type: ignore[method-assign]
    assert len(recent_changes(MappingStore(table), date(2026, 12, 19))) == 3


def test_a_change_noted_by_another_run_meanwhile_is_not_noted_twice(
    table: "Table", monkeypatch: pytest.MonkeyPatch
) -> None:
    api = FakeBoond()
    written_lead(table)
    monkeypatch.setattr(EnrichmentSnapshots, "claim", lambda *args, **kwargs: False)

    done = run(api, Reader(customer_account(), leads=(engagement(),)), table)

    assert (done.unchanged, done.noted, done.recorded, api.actions) == (1, 0, 0, {})
