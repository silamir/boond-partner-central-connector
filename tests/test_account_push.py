"""Boond companies sent to Partner Central by batch, after two validations: fictitious data."""

import asyncio
import html
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest
from account_fakes import customer_account
from boond_fakes import FakeBoond, result
from botocore.exceptions import ClientError
from partner import DEMO_SETTINGS

from boond_partner_central import account_batches, account_push
from boond_partner_central.account_batches import (
    SOURCE_CHANGED,
    AccountPayload,
    companies_in_states,
    known,
    propose_batches,
)
from boond_partner_central.account_push import (
    UNREADABLE,
    CustomerAccountWriter,
    PushWrites,
    request_confirmations,
    write_confirmed,
)
from boond_partner_central.boond_records import BoondReadError
from boond_partner_central.mappings import (
    Action,
    Confirmation,
    MappingStore,
    State,
    Subject,
    TransitionRefused,
    boond,
    partner_central,
)
from boond_partner_central.matching import CompanyFacts
from boond_partner_central.review import sync_decisions
from boond_partner_central.review_queue import Anchor, BoondReviewQueue, ReviewError

if TYPE_CHECKING:
    from types_boto3_dynamodb.service_resource import Table

DEMO = 3
VALIDATOR = boond("resource", 1)
SETTINGS = replace(
    DEMO_SETTINGS, push_company_states=(0, 1, 4, 5, 6), push_batch_size=2, push_batches_per_run=5
)
NOW = "2026-12-26T10:00:00+00:00"


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(account_push, "_now", lambda: NOW)


class Reader:
    catalog = "Sandbox"

    def __init__(self, *accounts: dict[str, Any]) -> None:
        self.accounts = list(accounts)

    def list_customer_accounts(self) -> list[dict[str, Any]]:
        return self.accounts


class Selling:
    """``CreateCustomerAccount`` of the Selling API, with the errors to raise by company."""

    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []
        self.errors: dict[str, str] = {}

    def create_customer_account(self, **arguments: Any) -> dict[str, Any]:
        code = self.errors.get(arguments["PartnerAccountIdentifier"])
        if code:
            raise ClientError({"Error": {"Code": code, "Message": "non"}}, "CreateCustomerAccount")
        self.created.append(arguments)
        return {"Id": f"cust-new-{len(self.created)}", "Status": "PENDING"}


@pytest.fixture
def boond_api() -> FakeBoond:
    api = FakeBoond()
    companies = {
        7540: ("Altiplano Énergie", 0),  # already a customer account
        7541: ("Brisach Santé", 1),
        7542: ("Corvette Retail", 4),
        7543: ("Delta Mobilités", 8),  # « Ne plus contacter »
        7544: ("Eole Conseil", 0),
    }
    for ident, (name, state) in companies.items():
        website = "" if ident == 7544 else f"www.{name.split()[0].lower()}.example"
        api.company(ident, name=name, website=website, country="France", state=state, flags=[DEMO])
    api.company(9000, name="Société Réelle SA", country="France", state=1)  # no demo flag
    return api


@pytest.fixture
def reader() -> Reader:
    return Reader(customer_account(partner_id="BOOND-CSOC7540"))


def run(coroutine: Any) -> Any:
    return asyncio.run(coroutine)


def propose(api: FakeBoond, reader: Reader, table: "Table", settings: Any = SETTINGS) -> Any:
    queue = BoondReviewQueue(api)
    return run(propose_batches(MappingStore(table), queue, reader, settings, VALIDATOR))  # type: ignore[arg-type]


def confirm(api: FakeBoond, table: "Table") -> Any:
    queue = BoondReviewQueue(api)
    store = MappingStore(table)
    return run(request_confirmations(store, queue, SETTINGS, VALIDATOR, "Sandbox"))


def write(api: FakeBoond, table: "Table", selling: Selling) -> PushWrites:
    writer = CustomerAccountWriter(selling, "Sandbox")  # type: ignore[arg-type]
    queue = BoondReviewQueue(api)
    return run(write_confirmed(MappingStore(table), queue, writer, SETTINGS, VALIDATOR))  # type: ignore[no-any-return]


def decide(api: FakeBoond, table: "Table", action: str, flag: str) -> Any:
    api.decide(boond("action", action), flag)
    return run(sync_decisions(MappingStore(table), BoondReviewQueue(api)))


def text(api: FakeBoond, action: str) -> list[str]:
    return html.unescape(api.actions[action]["arguments"]["text"]).split("<br>")


def proposal(table: "Table", company: int) -> Any:
    return MappingStore(table).get(Subject(boond("company", company), Action.ACCOUNT_TO_PC))


def test_companies_unknown_to_partner_central_are_proposed_by_batch(
    boond_api: FakeBoond, reader: Reader, table: "Table"
) -> None:
    done = propose(boond_api, reader, table)

    assert (done.proposed, done.skipped) == (3, 0)
    assert done.batches == ["boond#action#100", "boond#action#101"]
    assert sorted(boond_api.actions) == ["100", "101"]
    first = boond_api.actions["100"]
    assert first["arguments"]["resourceId"] == "1"
    assert first["flags"] == {2}  # « ACE à valider »
    lines = text(boond_api, "100")
    assert lines[0] == (
        "Co-sell AWS · Déclarer des comptes clients dans Partner Central · à valider"
    )
    assert lines[3:5] == [
        "- Société Boond 7541 · Brisach Santé · https://www.brisach.example · FR",
        "- Société Boond 7542 · Corvette Retail · https://www.corvette.example · FR",
    ]
    assert "la décision vaut pour tout le lot" in lines[-1]
    assert text(boond_api, "101")[3] == ("- Société Boond 7544 · Eole Conseil · sans site web · FR")
    assert proposal(table, 7541).review == boond("action", "100")
    assert proposal(table, 7540) is None and proposal(table, 9000) is None
    # Already proposed: nothing new on the next run.
    assert propose(boond_api, reader, table).proposed == 0
    assert len(boond_api.actions) == 2


def test_a_validated_then_confirmed_batch_creates_exactly_the_accounts_shown(
    boond_api: FakeBoond, reader: Reader, table: "Table"
) -> None:
    propose(boond_api, reader, table)
    decisions = decide(boond_api, table, "100", "ACE validé")
    assert len(decisions.validated) == 2

    confirmations = confirm(boond_api, table)

    (posted,) = confirmations.posted
    action = posted.removeprefix("boond#action#")
    assert boond_api.actions[action]["flags"] == {6}  # « ACE à confirmer »
    lines = text(boond_api, action)
    assert lines[3] == (
        "- CreateCustomerAccount · catalog Sandbox · PartnerAccountIdentifier BOOND-CSOC7541 · "
        "CompanyName « Brisach Santé » · WebsiteUrl https://www.brisach.example · CountryCode FR"
    )
    waiting = proposal(table, 7541)
    assert waiting.state is State.CONFIRMING and waiting.confirmation.direct

    selling = Selling()
    assert write(boond_api, table, selling).pending == 2  # not confirmed yet
    boond_api.decide(boond("action", action), "ACE confirmé", replacing="ACE à confirmer")
    done = write(boond_api, table, selling)

    assert done.written == ["pc#account#cust-new-1", "pc#account#cust-new-2"]
    assert selling.created[0] == {
        "Catalog": "Sandbox",
        "Account": {
            "CompanyName": "Brisach Santé",
            "WebsiteUrl": "https://www.brisach.example",
            "Address": {"CountryCode": "FR"},
        },
        "PartnerAccountIdentifier": "BOOND-CSOC7541",
        "ClientToken": f"BOOND-CSOC7541-{proposal(table, 7541).version}",
    }
    store = MappingStore(table)
    (link,) = store.links_of(boond("company", 7541))
    assert link.partner_central == partner_central("account", "cust-new-1")
    report = text(boond_api, max(boond_api.actions, key=int))
    assert report[0] == "Co-sell AWS · Déclarer des comptes clients dans Partner Central · résultat"
    assert report[-2:] == [
        "- Société Boond 7541 → compte client cust-new-1",
        "- Société Boond 7542 → compte client cust-new-2",
    ]
    # Written: never proposed again, never written twice.
    assert write(boond_api, table, selling).written == []
    assert propose(boond_api, reader, table).proposed == 0


def test_a_refused_batch_is_not_proposed_again(
    boond_api: FakeBoond, reader: Reader, table: "Table"
) -> None:
    propose(boond_api, reader, table)
    decisions = decide(boond_api, table, "100", "ACE refusé")
    assert len(decisions.refused) == 2
    assert propose(boond_api, reader, table).proposed == 0
    assert confirm(boond_api, table).posted == []


def test_a_confirmation_refused_closes_the_batch(
    boond_api: FakeBoond, reader: Reader, table: "Table"
) -> None:
    propose(boond_api, reader, table)
    decide(boond_api, table, "100", "ACE validé")
    (posted,) = confirm(boond_api, table).posted
    action = boond("action", posted.removeprefix("boond#action#"))
    boond_api.decide(action, "ACE refusé", replacing="ACE à confirmer")
    selling = Selling()

    done = write(boond_api, table, selling)

    assert (done.refused, selling.created) == (2, [])
    assert proposal(table, 7541).state is State.REFUSED


def test_a_company_changed_since_its_validation_is_proposed_again(
    boond_api: FakeBoond, reader: Reader, table: "Table"
) -> None:
    propose(boond_api, reader, table)
    decide(boond_api, table, "100", "ACE validé")
    boond_api.companies["7541"]["name"] = "Brisach Santé Groupe"
    del boond_api.companies["7542"]  # deleted from Boond

    done = confirm(boond_api, table)

    assert (done.changed, done.posted) == (2, [])
    assert proposal(table, 7541).error_code == SOURCE_CHANGED
    assert proposal(table, 7542).error_code == UNREADABLE
    again = propose(boond_api, reader, table)
    assert again.proposed == 1  # 7541 with its new name; 7542 is left out
    assert "Brisach Santé Groupe" in text(boond_api, max(boond_api.actions, key=int))[3]


def test_a_company_changed_after_its_confirmation_is_not_written(
    boond_api: FakeBoond, reader: Reader, table: "Table"
) -> None:
    propose(boond_api, reader, table)
    decide(boond_api, table, "100", "ACE validé")
    (posted,) = confirm(boond_api, table).posted
    boond_api.decide(
        boond("action", posted.removeprefix("boond#action#")),
        "ACE confirmé",
        replacing="ACE à confirmer",
    )
    boond_api.companies["7541"]["website"] = "www.brisach-sante.example"
    selling = Selling()

    done = write(boond_api, table, selling)

    assert (done.changed, len(done.written)) == (1, 1)
    assert [c["PartnerAccountIdentifier"] for c in selling.created] == ["BOOND-CSOC7542"]
    assert text(boond_api, max(boond_api.actions, key=int))[-2] == (
        "- Société Boond 7541 : modifiée dans Boond, non envoyée."
    )


def test_partner_central_refusals_and_busy_moments(
    boond_api: FakeBoond, reader: Reader, table: "Table"
) -> None:
    propose(boond_api, reader, table)
    decide(boond_api, table, "100", "ACE validé")
    (posted,) = confirm(boond_api, table).posted
    action = boond("action", posted.removeprefix("boond#action#"))
    boond_api.decide(action, "ACE confirmé", replacing="ACE à confirmer")
    selling = Selling()
    selling.errors = {
        "BOOND-CSOC7541": "ValidationException",
        "BOOND-CSOC7542": "ThrottlingException",
    }

    done = write(boond_api, table, selling)

    assert done.failed == ["boond#company#7541 ValidationException"]
    assert done.retried == 1
    assert proposal(table, 7541).error_code == "ValidationException"
    assert proposal(table, 7542).state is State.CONFIRMING
    del selling.errors["BOOND-CSOC7542"]
    assert write(boond_api, table, selling).written == ["pc#account#cust-new-1"]


def test_a_batch_that_never_reached_boond_is_proposed_again(
    boond_api: FakeBoond, reader: Reader, table: "Table"
) -> None:
    boond_api.errors["boond_actions_create"] = "BoondManager API 500"
    with pytest.raises(ReviewError):
        propose(boond_api, reader, table)
    assert proposal(table, 7541).review is None
    assert run(sync_decisions(MappingStore(table), BoondReviewQueue(boond_api))).pending == 0
    del boond_api.errors["boond_actions_create"]

    done = propose(boond_api, reader, table)

    assert done.proposed == 3
    assert proposal(table, 7541).review is not None


def test_nothing_is_proposed_without_push_states_or_validator(
    boond_api: FakeBoond, reader: Reader, table: "Table"
) -> None:
    assert propose(boond_api, reader, table, settings=DEMO_SETTINGS).proposed == 0
    assert boond_api.calls == []
    queue = BoondReviewQueue(boond_api)
    with pytest.raises(ReviewError, match="ressource"):
        run(propose_batches(MappingStore(table), queue, reader, SETTINGS, None))  # type: ignore[arg-type]


def test_a_confirmation_needs_a_validator(
    boond_api: FakeBoond, reader: Reader, table: "Table"
) -> None:
    store, queue = MappingStore(table), BoondReviewQueue(boond_api)
    other = Subject(boond("opportunity", 1), Action.OPPORTUNITY_TO_ACE)
    store.propose(other, "v1")
    store.validate(other, "v1", "boond:action:9")  # not a batch: left alone
    assert run(request_confirmations(store, queue, SETTINGS, None, "Sandbox")).posted == []
    propose(boond_api, reader, table)
    decide(boond_api, table, "100", "ACE validé")
    with pytest.raises(ReviewError, match="ressource"):
        run(request_confirmations(store, queue, SETTINGS, None, "Sandbox"))


def test_unreadable_companies_and_companies_without_name_are_skipped(
    boond_api: FakeBoond, reader: Reader, table: "Table"
) -> None:
    boond_api.companies["7541"]["name"] = " "
    boond_api.companies["7542"]["state"] = 4
    original = boond_api._boond_companies_information

    def information(arguments: dict[str, Any]) -> Any:
        if arguments["id"] == "7542":
            return result("BoondManager API 500", error=True)
        return original(arguments)

    boond_api._boond_companies_information = information  # type: ignore[method-assign]
    done = propose(boond_api, reader, table)
    assert (done.proposed, done.skipped) == (1, 2)


def test_a_race_with_another_run_is_left_to_it(
    boond_api: FakeBoond, reader: Reader, table: "Table", monkeypatch: pytest.MonkeyPatch
) -> None:
    def taken(*args: Any) -> None:
        raise TransitionRefused("déjà notée")

    monkeypatch.setattr(MappingStore, "attach_review", taken)
    assert propose(boond_api, reader, table).proposed == 3
    monkeypatch.setattr(MappingStore, "get", lambda self, subject: None)
    assert propose(boond_api, reader, table).proposed == 0


def test_a_refusal_on_a_batch_that_changed_meanwhile_is_skipped(
    boond_api: FakeBoond, reader: Reader, table: "Table", monkeypatch: pytest.MonkeyPatch
) -> None:
    propose(boond_api, reader, table)
    decide(boond_api, table, "100", "ACE validé")
    (posted,) = confirm(boond_api, table).posted
    boond_api.decide(
        boond("action", posted.removeprefix("boond#action#")),
        "ACE refusé",
        replacing="ACE à confirmer",
    )

    def changed(*args: Any) -> None:
        raise TransitionRefused("changée")

    monkeypatch.setattr(MappingStore, "refuse", changed)
    assert write(boond_api, table, Selling()).refused == 0


def test_a_report_that_boond_refuses_leaves_the_accounts_created(
    boond_api: FakeBoond, reader: Reader, table: "Table"
) -> None:
    propose(boond_api, reader, table)
    decide(boond_api, table, "100", "ACE validé")
    (posted,) = confirm(boond_api, table).posted
    boond_api.decide(
        boond("action", posted.removeprefix("boond#action#")),
        "ACE confirmé",
        replacing="ACE à confirmer",
    )
    boond_api.errors["boond_actions_create"] = "BoondManager API 500"
    assert len(write(boond_api, table, Selling()).written) == 2


def test_without_validator_the_accounts_are_created_without_report(
    boond_api: FakeBoond, reader: Reader, table: "Table"
) -> None:
    propose(boond_api, reader, table)
    decide(boond_api, table, "100", "ACE validé")
    (posted,) = confirm(boond_api, table).posted
    boond_api.decide(
        boond("action", posted.removeprefix("boond#action#")),
        "ACE confirmé",
        replacing="ACE à confirmer",
    )
    actions = len(boond_api.actions)
    writer = CustomerAccountWriter(Selling(), "Sandbox")  # type: ignore[arg-type]
    store, queue = MappingStore(table), BoondReviewQueue(boond_api)
    assert len(run(write_confirmed(store, queue, writer, SETTINGS, None)).written) == 2
    assert len(boond_api.actions) == actions


def test_companies_are_read_page_by_page(
    boond_api: FakeBoond, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(account_batches, "PAGE_SIZE", 2)
    found = run(companies_in_states(boond_api, [0, 1, 4], DEMO))
    assert [c.id for c in found] == ["7540", "7541", "7542", "7544"]
    pages = [a["page"] for tool, a in boond_api.calls if tool == "boond_companies_search"]
    assert pages == [1, 2]
    monkeypatch.setattr(account_batches, "MAX_PAGES", 1)
    assert len(run(companies_in_states(boond_api, [0, 1, 4], None))) == 2


def test_a_truncated_page_is_an_error(
    boond_api: FakeBoond, monkeypatch: pytest.MonkeyPatch
) -> None:
    def truncated(arguments: dict[str, Any]) -> Any:
        return result("Total: 900 company(s)\n\n[#1] | name: A\n\n[Résultats tronqués : 1/2]")

    monkeypatch.setattr(boond_api, "_boond_companies_search", truncated)
    with pytest.raises(BoondReadError, match="tronquée"):
        run(companies_in_states(boond_api, [0], None))


def test_known_skips_mapped_companies_and_keeps_changed_ones(table: "Table") -> None:
    store = MappingStore(table)
    mapped = Subject(boond("company", 1), Action.ACCOUNT_MAPPING)
    store.propose(mapped, "v1", target=partner_central("account", "a1"))
    store.validate(mapped, "v1", "boond:action:9")
    store.mark_written(mapped, "v1", partner_central("account", "a1"))
    changed = Subject(boond("company", 2), Action.ACCOUNT_TO_PC)
    store.propose(changed, "v1")
    store.validate(changed, "v1", "boond:action:9")
    store.mark_error(changed, "v1", SOURCE_CHANGED)
    other = Subject(boond("opportunity", 3), Action.OPPORTUNITY_TO_ACE)
    store.propose(other, "v1")

    found = known(store, [{"PartnerAccountIdentifier": "CRM-4"}, {}], "BOOND-CSOC")

    assert found.excluded == frozenset({boond("company", 1)})
    assert found.orphans == ()


def test_the_payload_keeps_only_what_partner_central_accepts() -> None:
    company = boond("company", 12)
    assert AccountPayload.of(company, CompanyFacts(" \n "), "BOOND-CSOC") is None
    long = AccountPayload.of(
        company, CompanyFacts("A" * 130, "x" * 300, country="France"), "BOOND-CSOC"
    )
    assert long is not None
    assert (len(long.name), long.website, long.country) == (120, "", "")
    assert long.request("AWS") == {
        "Catalog": "AWS",
        "Account": {"CompanyName": "A" * 120},
        "PartnerAccountIdentifier": "BOOND-CSOC12",
    }
    same = AccountPayload.of(company, CompanyFacts("A" * 130, "x" * 300), "BOOND-CSOC")
    assert same is not None and same.version == long.version
    other = AccountPayload.of(company, CompanyFacts("B"), "BOOND-CSOC")
    assert other is not None and other.version != long.version
    assert other.write_line("AWS").endswith("CompanyName « B »")


def test_a_direct_confirmation_has_no_partner_central_session(table: "Table") -> None:
    action = boond("action", 9)
    with pytest.raises(ValueError, match="écriture directe"):
        Confirmation(action, "", ("toolu_1",), NOW)
    store = MappingStore(table)
    subject = Subject(boond("company", 1), Action.ACCOUNT_TO_PC)
    store.propose(subject, "v1")
    store.validate(subject, "v1", "boond:action:8")
    store.await_confirmation(subject, "v1", Confirmation(action, "", (), NOW))
    stored = store.get(subject)
    assert stored is not None and stored.confirmation == Confirmation(action, "", (), NOW)
    assert stored.confirmation.direct


def test_a_batch_text_is_bounded(boond_api: FakeBoond) -> None:
    queue = BoondReviewQueue(boond_api)
    with pytest.raises(ValueError, match="lot vide"):
        run(queue.post_batch(Anchor(VALIDATOR), [], confirmation=False))
    with pytest.raises(ValueError, match="lot vide"):
        run(queue.post_batch(Anchor(VALIDATOR), ["x" * 9000], confirmation=True))
