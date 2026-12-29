"""Customer accounts aligned with Boond, with no human validation: fictitious companies."""

import asyncio
import html
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest
from account_fakes import MODIFIED, customer_account
from boond_fakes import FakeBoond
from botocore.exceptions import ClientError
from partner import DEMO_SETTINGS, SETTINGS

from boond_partner_central import account_sync
from boond_partner_central.account_issues import IssueKind
from boond_partner_central.account_plan import AccountPlan, plan_accounts, seen_values
from boond_partner_central.account_push import CustomerAccountWriter
from boond_partner_central.account_sync import AccountDesk, AccountSync
from boond_partner_central.mappings import (
    Action,
    MappingStore,
    State,
    Subject,
    boond,
    partner_central,
)
from boond_partner_central.review_queue import BoondReviewQueue, ReviewError

if TYPE_CHECKING:
    from types_boto3_dynamodb.service_resource import Table

VALIDATOR = boond("resource", 1)
AUTO = replace(SETTINGS, push_company_states=(1, 4, 5, 6), push_automatic=True)


class PartnerCentral:
    """Customer accounts of the Selling API: what is written is read by the next run."""

    catalog = "AWS"

    def __init__(self, *accounts: dict[str, Any]) -> None:
        self.accounts = list(accounts)
        self.errors: dict[str, str] = {}
        """Error code by partner identifier or account identifier."""
        self.tokens: list[str] = []
        self.updates: list[dict[str, Any]] = []

    def list_customer_accounts(self) -> list[dict[str, Any]]:
        """As ``SearchCustomerAccounts``: of the account itself, the name only."""
        return [
            {**a, "CustomerAccount": {"CompanyName": a["CustomerAccount"]["CompanyName"]}}
            for a in self.accounts
        ]

    def _raise(self, key: str, operation: str) -> None:
        if key in self.errors:
            raise ClientError({"Error": {"Code": self.errors[key], "Message": "non"}}, operation)

    def create_customer_account(self, **request: Any) -> dict[str, Any]:
        self._raise(request["PartnerAccountIdentifier"], "CreateCustomerAccount")
        self.tokens.append(request["ClientToken"])
        account = customer_account(
            f"cust-new-{len(self.tokens)}",
            partner_id=request["PartnerAccountIdentifier"],
            company=request["Account"]["CompanyName"],
            website=request["Account"].get("WebsiteUrl"),
        )
        self.accounts.append(account)
        return {"Id": account["Id"], "Status": "PENDING"}

    def _account(self, ident: str) -> dict[str, Any]:
        return next(a for a in self.accounts if a["Id"] == ident)

    def get_customer_account(self, identifier: str = "", **request: Any) -> dict[str, Any]:
        """For the reader (``identifier``) and for the writer (Selling API request)."""
        found = self._account(identifier or request["Identifier"])
        shown = {k: v for k, v in found.items() if k != "CustomerAccount"}
        return {**shown, "Account": found["CustomerAccount"]}

    def update_customer_account(self, **request: Any) -> dict[str, Any]:
        self._raise(request["Identifier"], "UpdateCustomerAccount")
        self.updates.append(request)
        self._account(request["Identifier"])["CustomerAccount"] = request["Account"]
        return {}


@pytest.fixture(autouse=True)
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Waits between two writes, not slept."""
    found: list[float] = []
    monkeypatch.setattr("boond_partner_central.account_sync.time.sleep", found.append)
    return found


@pytest.fixture
def api() -> FakeBoond:
    found = FakeBoond()
    client(found, 7540, "Altiplano Énergie", "www.altiplano.example")
    client(found, 7541, "Brisach Santé", "www.brisach.example")
    client(found, 7542, "Corvette Retail", "")
    client(found, 7543, "Delta Mobilités", "www.delta.example", state=0)  # a prospect
    return found


def client(api: FakeBoond, ident: int, name: str, website: str, state: int = 1) -> None:
    api.company(ident, name=name, website=website, country="France", state=state)


def sync(api: FakeBoond, pc: PartnerCentral, table: "Table", **options: Any) -> AccountSync:
    settings = options.pop("settings", AUTO)
    validator = options.pop("validator", VALIDATOR)
    writer = CustomerAccountWriter(pc, pc.catalog)  # type: ignore[arg-type]
    queue = BoondReviewQueue(api)
    return asyncio.run(
        account_sync.sync_accounts(
            AccountDesk(MappingStore(table), queue, pc, writer, validator),  # type: ignore[arg-type]
            settings,
            **options,
        )
    )


def plan(api: FakeBoond, pc: PartnerCentral, table: "Table") -> AccountPlan:
    return asyncio.run(
        plan_accounts(MappingStore(table), api, pc, AUTO)  # type: ignore[arg-type]
    )


def known_account(**fields: Any) -> dict[str, Any]:
    return customer_account(website="https://altiplano.example", **fields)


def proposal(table: "Table", company: int) -> Any:
    return MappingStore(table).get(Subject(boond("company", company), Action.ACCOUNT_TO_PC))


def reports(api: FakeBoond) -> list[list[str]]:
    return [
        html.unescape(a["arguments"]["text"]).split("<br>")
        for a in api.actions.values()
        if a["arguments"].get("resourceId") == "1"
    ]


def test_missing_clients_are_created_once_with_a_report(api: FakeBoond, table: "Table") -> None:
    pc = PartnerCentral(known_account())

    done = sync(api, pc, table)

    assert [payload.partner_id for payload, _ in done.created] == [
        "BOOND-CSOC7541",
        "BOOND-CSOC7542",
    ]
    written = proposal(table, 7541)
    assert (written.state, written.review) == (State.WRITTEN, None)
    (link,) = MappingStore(table).links_of(boond("company", 7541))
    assert link.partner_central == partner_central("account", "cust-new-1")
    (report,) = reports(api)
    assert report[0] == "Co-sell AWS · mappage des comptes clients · compte rendu"
    assert "Comptes créés : 2 · mis à jour : 0 · refusés : 0 · restant à créer : 0" in report[2]
    assert "- Société Boond 7541 → compte client cust-new-1" in report
    (action,) = api.actions.values()
    assert action["flags"] == set()  # nothing to decide

    again = sync(api, pc, table)
    assert (again.created, again.updated, again.reported) == ([], [], False)
    assert (len(pc.tokens), pc.updates) == (2, [])


def test_writes_follow_the_rate_of_partner_central(
    api: FakeBoond, table: "Table", waits: list[float]
) -> None:
    done = sync(api, PartnerCentral(customer_account()), table)
    assert (len(done.updated), len(done.created)) == (1, 2)
    assert waits[0] == 0  # nothing to wait for before the first write
    assert len(waits) == 3 and all(0.5 < wait <= 1 for wait in waits[1:])


def test_the_plan_writes_nothing(api: FakeBoond, table: "Table") -> None:
    pc = PartnerCentral(known_account())
    found = plan(api, pc, table)
    assert (found.companies, len(found.create), len(found.seen)) == (3, 2, 1)
    assert table.scan()["Items"] == []
    assert not (pc.tokens or api.actions)


def test_a_run_creates_at_most_its_limit(api: FakeBoond, table: "Table") -> None:
    pc = PartnerCentral()
    done = sync(api, pc, table, limit=1)
    assert (len(done.created), done.waiting) == (1, 2)
    few = replace(AUTO, push_creations_per_run=1)
    assert len(sync(api, pc, table, settings=few, limit=50).created) == 1
    assert len(sync(api, pc, table).created) == 1


def test_likely_duplicates_are_held_back(api: FakeBoond, table: "Table") -> None:
    client(api, 7550, "BRISACH SANTE", "www.autre.example")  # same name as 7541
    client(api, 7551, "Filiale Altiplano", "https://altiplano.example")  # site of an account
    for ident in range(7560, 7565):  # five subsidiaries on one site
        client(api, ident, f"Groupe Eole {ident}", "eole.example")
    pc = PartnerCentral(known_account())

    done = sync(api, pc, table)

    assert [payload.company.id for payload, _ in done.created] == ["7542"]
    assert done.issues == {"same_company": 8}
    held = {i.company.id: i.action for i in plan(api, pc, table).issues if i.company}
    assert "société Boond 7550" in held["7541"]
    assert "compte client cust-acc-1" in held["7551"]
    assert "et 1 autres" in held["7560"]


def test_a_company_without_a_usable_name_waits(api: FakeBoond, table: "Table") -> None:
    client(api, 7570, "null", "")
    client(api, 7571, "???", "")
    pc = PartnerCentral()
    companies = [payload.company.id for payload, _ in sync(api, pc, table).created]
    assert "7570" not in companies
    assert "7571" in companies


def test_only_what_changes_in_boond_is_sent(api: FakeBoond, table: "Table") -> None:
    account = known_account()
    account["CustomerAccount"] |= {"Domain": "altiplano.example", "Industry": "Energy"}
    pc = PartnerCentral(account)
    assert sync(api, pc, table).updated == []  # same values: only seen

    client(api, 7540, "Altiplano Groupe", "www.altiplano-groupe.example")
    (update,) = sync(api, pc, table).updated

    assert update.fields == ("name", "website")
    (sent,) = pc.updates
    assert sent == {
        "Catalog": "AWS",
        "Identifier": "cust-acc-1",
        "Account": {
            "CompanyName": "Altiplano Groupe",
            "WebsiteUrl": "https://www.altiplano-groupe.example",
            "Address": {"CountryCode": "FR"},
            "Industry": "Energy",
        },
        "LastModifiedDate": MODIFIED,
        "PartnerAccountIdentifier": "BOOND-CSOC7540",
    }
    assert any("nom, site web mis à jour dans cust-acc-1" in line for line in reports(api)[-1])
    assert sync(api, pc, table).updated == []


def test_the_first_time_only_missing_values_are_sent(api: FakeBoond, table: "Table") -> None:
    account = customer_account("cust-acc-2", partner_id="BOOND-CSOC7541", company="Ancien Nom")
    account["CustomerAccount"].pop("Address")
    pc = PartnerCentral(known_account(), account)

    done = sync(api, pc, table)

    assert [u.fields for u in done.updated] == [("website", "country")]
    assert pc.updates[0]["Account"]["CompanyName"] == "Ancien Nom"
    for _ in range(2):  # the different name is listed at each run, never overwritten
        found = plan(api, pc, table)
        assert [(i.kind, i.action) for i in found.issues] == [
            (IssueKind.DIFFERENT, "Vérifier et corriger d'un côté ou de l'autre : nom")
        ]
        assert found.update == []


def test_an_account_already_complete_is_left_alone(api: FakeBoond, table: "Table") -> None:
    account = known_account()
    account["CustomerAccount"]["Address"]["City"] = "Lyon"
    pc = PartnerCentral(account)

    found = plan(api, pc, table)

    assert (found.update, found.issues) == ([], [])
    writer = CustomerAccountWriter(pc, "AWS")  # type: ignore[arg-type]
    writer.update(partner_central("account", "cust-acc-1"), {"country": "FR"})
    assert pc.updates[0]["Account"]["Address"] == {"CountryCode": "FR", "City": "Lyon"}


def test_the_website_of_an_existing_account_reveals_a_duplicate(
    api: FakeBoond, table: "Table"
) -> None:
    other = customer_account(partner_id="", company="Autre Nom", website="https://brisach.example")
    found = plan(api, PartnerCentral(other), table)
    assert [i.company for i in found.issues] == [boond("company", 7541)]


def test_an_account_without_partner_identifier_is_updated_without_it(table: "Table") -> None:
    account = customer_account(partner_id="")
    account["LastModifiedDate"] = ""
    pc = PartnerCentral(account)
    writer = CustomerAccountWriter(pc, "AWS")  # type: ignore[arg-type]
    assert writer.update(partner_central("account", "cust-acc-1"), {"country": "BE"})
    assert "PartnerAccountIdentifier" not in pc.updates[0]
    assert pc.updates[0]["LastModifiedDate"] == MODIFIED
    assert pc.updates[0]["Account"]["Address"] == {"CountryCode": "BE"}


def test_a_refused_update_waits_for_a_change_in_boond(api: FakeBoond, table: "Table") -> None:
    pc = PartnerCentral(known_account())
    sync(api, pc, table)
    client(api, 7540, "Altiplano Groupe", "www.altiplano.example")
    pc.errors["cust-acc-1"] = "ValidationException"

    refused = sync(api, pc, table)
    assert [code for _, code in refused.refused] == ["ValidationException"]
    assert any("ValidationException" in line for line in reports(api)[-1])
    count = len(api.actions)
    again = sync(api, pc, table)
    assert (again.refused, again.issues, len(api.actions)) == ([], {"refused": 1}, count)

    pc.errors.clear()
    client(api, 7540, "Altiplano Holding", "www.altiplano.example")
    assert [u.fields for u in sync(api, pc, table).updated] == [("name",)]


def test_an_account_changed_meanwhile_is_read_again(api: FakeBoond, table: "Table") -> None:
    pc = PartnerCentral(customer_account())
    pc.errors["cust-acc-1"] = "ConflictException"
    done = sync(api, pc, table, limit=0)
    assert (done.updated, done.refused, done.stopped) == ([], [], None)
    pc.errors.clear()
    assert len(sync(api, pc, table, limit=0).updated) == 1


def test_a_refused_creation_waits_for_a_change_in_boond(api: FakeBoond, table: "Table") -> None:
    pc = PartnerCentral(known_account())
    pc.errors["BOOND-CSOC7541"] = "ValidationException"

    done = sync(api, pc, table)
    assert [(p.company.id, code) for p, code in done.refused] == [("7541", "ValidationException")]
    assert len(done.created) == 1
    assert sync(api, pc, table).issues == {"refused": 1}

    pc.errors.clear()
    client(api, 7541, "Brisach Santé", "www.brisach-sante.example")
    assert len(sync(api, pc, table).created) == 1


def test_any_other_error_stops_the_writes_and_the_next_run_resumes(
    api: FakeBoond, table: "Table"
) -> None:
    pc = PartnerCentral(customer_account())  # its website is missing: one update to send
    pc.errors = {"BOOND-CSOC7541": "ServiceQuotaExceededException"}

    done = sync(api, pc, table)
    assert (done.stopped, done.created, done.waiting) == ("ServiceQuotaExceededException", [], 2)
    assert proposal(table, 7541).state is State.VALIDATED

    pc.errors.clear()
    client(api, 7541, "Brisach Santé Groupe", "www.brisach.example")  # changed since
    done = sync(api, pc, table)
    assert [payload.name for payload, _ in done.created] == [
        "Brisach Santé Groupe",
        "Corvette Retail",
    ]


def test_an_interrupted_creation_is_resumed_with_the_same_token(
    api: FakeBoond, table: "Table"
) -> None:
    pc = PartnerCentral(known_account())
    pc.errors["BOOND-CSOC7541"] = "InternalServerException"
    sync(api, pc, table)
    version = proposal(table, 7541).version
    pc.errors.clear()
    sync(api, pc, table)
    assert pc.tokens[0] == f"BOOND-CSOC7541-{version}"


def test_updates_stop_with_the_run(api: FakeBoond, table: "Table") -> None:
    accounts = [customer_account(), customer_account("cust-acc-2", partner_id="BOOND-CSOC7541")]
    pc = PartnerCentral(*accounts)
    pc.errors["cust-acc-1"] = "AccessDeniedException"
    done = sync(api, pc, table)
    assert (done.stopped, pc.updates, done.waiting) == ("AccessDeniedException", [], 1)


def test_a_decision_taken_by_a_person_is_kept(api: FakeBoond, table: "Table") -> None:
    store = MappingStore(table)
    subject = Subject(boond("company", 7541), Action.ACCOUNT_TO_PC)
    store.propose(subject, "v1")
    store.refuse(subject, "v1", "boond:action:9")
    pc = PartnerCentral(known_account())
    found = plan(api, pc, table)
    assert [payload.company.id for payload in found.create] == ["7542"]
    # Refused between the plan and the write: nothing is created.
    payload = replace(found.create[0], company=boond("company", 7541))
    run = account_sync._Run(store, CustomerAccountWriter(pc, "AWS"))  # type: ignore[arg-type]
    store.propose(subject, payload.version)
    store.refuse(subject, payload.version, "boond:action:9")
    run.create(payload)
    assert pc.tokens == []


def test_accounts_to_check_have_an_expected_action(api: FakeBoond, table: "Table") -> None:
    pc = PartnerCentral(
        known_account(status="ACTION_REQUIRED", existing="cust-acc-9"),
        customer_account(
            "cust-acc-2",
            partner_id="BOOND-CSOC7541",
            company="Brisach Santé",
            website="https://brisach.example",
            status="NO_MATCH_FOUND",
        ),
        customer_account(
            "cust-acc-3",
            partner_id="BOOND-CSOC7542",
            company="Corvette Retail",
            status="NO_MATCH_FOUND",
        ),
        customer_account("cust-acc-4", partner_id="BOOND-CSOC7543", company="Delta Mobilités"),
        customer_account("cust-acc-5", partner_id="CRM-1", company="Autre", status="PENDING"),
        customer_account(
            "cust-acc-6", partner_id="CRM-2", company="Fjord", status="ACTION_REQUIRED"
        ),
    )
    found = {(i.kind, i.account.id): i.action for i in plan(api, pc, table).issues if i.account}
    assert found == {
        (IssueKind.AWS_DUPLICATE, "cust-acc-1"): "Fusionner dans Partner Central avec cust-acc-9",
        (IssueKind.AWS_UNKNOWN, "cust-acc-2"): "Vérifier le nom et le site web dans Boond",
        (IssueKind.AWS_UNKNOWN, "cust-acc-3"): "Compléter le site web dans Boond",
        (IssueKind.OUT_OF_SCOPE, "cust-acc-4"): (
            "Vérifier que ce compte est toujours utile : rien n'est supprimé"
        ),
        (IssueKind.AWS_DUPLICATE, "cust-acc-6"): "Fusionner dans Partner Central",
    }


def test_the_scope_flag_bounds_the_clients(api: FakeBoond, table: "Table") -> None:
    api.company(9000, name="Du Jeu", website="", country="France", state=1, flags=[3])
    settings = replace(DEMO_SETTINGS, push_company_states=(1,), push_automatic=True)
    done = sync(api, PartnerCentral(), table, settings=settings)
    assert [payload.company.id for payload, _ in done.created] == ["9000"]


def test_the_report_lists_forty_lines_of_each_kind(api: FakeBoond, table: "Table") -> None:
    for ident in range(8000, 8045):
        client(api, ident, f"Client {ident}", "")
    done = sync(api, PartnerCentral(), table)
    assert len(done.created) == 48
    assert "- et 8 autres" in reports(api)[0]


def test_a_report_refused_by_boond_does_not_stop_the_run(
    api: FakeBoond, table: "Table", monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(*args: Any) -> None:
        raise ReviewError("boond_actions_create : 500")

    monkeypatch.setattr(BoondReviewQueue, "post_report", refused)
    done = sync(api, PartnerCentral(), table)
    assert (len(done.created), done.reported) == (3, False)


def test_automatic_writes_must_be_turned_on(api: FakeBoond, table: "Table") -> None:
    pc = PartnerCentral()
    with pytest.raises(ValueError, match="push_automatic"):
        sync(api, pc, table, settings=replace(AUTO, push_automatic=False))
    assert not (pc.tokens or api.actions)


def test_seen_values_follow_every_page() -> None:
    class Paged:
        def query(self, **kwargs: Any) -> dict[str, Any]:
            start = kwargs.get("ExclusiveStartKey")
            ident = "b" if start else "a"
            page: dict[str, Any] = {"Items": [{"pk": f"pc#account#{ident}", "seen": {}}]}
            return page if start else {**page, "LastEvaluatedKey": {"pk": "a"}}

    store = MappingStore(Paged())  # type: ignore[arg-type]
    assert [ref.id for ref in seen_values(store)] == ["a", "b"]
