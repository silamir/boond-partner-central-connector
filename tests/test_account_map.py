"""Account map: fictitious companies, opportunities and leads."""

import asyncio
from dataclasses import replace
from datetime import date
from typing import TYPE_CHECKING, Any

import pytest
from account_fakes import customer_account, enrichment
from boond_fakes import FakeBoond, result
from lead_fakes import FakeLeadReader, engagement
from partner import DEMO_SETTINGS, SETTINGS

from boond_partner_central import account_sources
from boond_partner_central.account_issues import IssueKind
from boond_partner_central.account_map import (
    AccountMap,
    Signals,
    Status,
    build_account_map,
    classify,
    cosell_by_company,
)
from boond_partner_central.account_sources import (
    BoondOpportunity,
    Companies,
    Sources,
    open_opportunities,
    parse_row,
)
from boond_partner_central.boond_records import BoondReadError
from boond_partner_central.enrichment_snapshots import EnrichmentSnapshots, Reading
from boond_partner_central.mappings import (
    Action,
    Confirmation,
    MappingStore,
    Subject,
    boond,
    partner_central,
)

if TYPE_CHECKING:
    from types_boto3_dynamodb.service_resource import Table

TODAY = date(2026, 12, 18)
DEMO = 3
ACTOR = "boond:action:100"


def ace(
    ident: str, company: str, website: str, stage: str = "Qualified", **life: Any
) -> dict[str, Any]:
    return {
        "Id": ident,
        "LastModifiedDate": "2026-12-10T10:00:00+00:00",
        "LifeCycle": {"Stage": stage, **life},
        "Customer": {
            "Account": {
                "CompanyName": company,
                "WebsiteUrl": website,
                "Address": {"CountryCode": "FR"},
            }
        },
    }


class MapReader(FakeLeadReader):
    catalog = "Sandbox"

    def __init__(self, opportunities: list[dict[str, Any]], *leads: dict[str, Any]) -> None:
        super().__init__(*leads)
        self.opportunities = opportunities
        self.accounts: list[dict[str, Any]] = []

    def list_opportunities(self) -> list[dict[str, Any]]:
        return self.opportunities

    def list_customer_accounts(self) -> list[dict[str, Any]]:
        return self.accounts

    def get_customer_account(self, identifier: str) -> dict[str, Any]:
        found = next(a for a in self.accounts if a["Id"] == identifier)
        return {**found, "Account": found["CustomerAccount"]}


@pytest.fixture
def boond_api() -> FakeBoond:
    """Demo set: five companies with the ``DEMO`` flag, and one real company outside it."""
    api = FakeBoond()
    names = {
        7540: ("Altiplano Énergie", "altiplano-energie"),
        7541: ("Brisach Santé", "brisach-sante"),
        7542: ("Corvette Retail", "corvette-retail"),
        7543: ("Delta Mobilités", "delta-mobilites"),
        7544: ("Eole Conseil", "eole-conseil"),
    }
    for ident, (name, domain) in names.items():
        api.company(ident, name=name, website=f"https://www.{domain}.example", flags=[DEMO])
    api.company(9000, name="Société Réelle SA", website="https://www.reelle.example")
    api.open_opportunity(2986, "Migration vers Amazon Redshift", "aws", company=7540, flags=(DEMO,))
    api.open_opportunity(2987, "Plateforme de données santé", "aws", company=7541, flags=(DEMO,))
    api.open_opportunity(2988, "Billettique sur AWS", "aws", company=7543, flags=(DEMO,))
    api.open_opportunity(2989, "Refonte de l'intranet", company=7544, flags=(DEMO,))
    api.open_opportunity(5000, "Projet réel", "aws", company=9000)
    api.open_opportunity(5001, "Opportunité importée", company=None)
    api.open_opportunity(5002, "Opportunité perdue", "aws", company=7540, state=2, flags=(DEMO,))
    return api


@pytest.fixture
def reader() -> MapReader:
    return MapReader(
        [
            ace("O1", "Brisach Santé", "https://www.brisach-sante.example"),
            ace(
                "O2",
                "Delta Mobilités",
                "delta-mobilites.example",
                "Prospect",
                TargetCloseDate="2027-01-29",
            ),
            ace("O3", "Inconnue SAS", "https://www.inconnue.example"),
            ace("O4", "Altiplano Énergie", "https://www.altiplano-energie.example", "Closed Lost"),
        ],
        engagement(
            "eng-1", company="Corvette Retail", website="https://www.corvette-retail.example"
        ),
        engagement("eng-2", company="Fjord Assurances", website="https://www.fjord.example"),
    )


def build(
    api: FakeBoond,
    reader: MapReader,
    table: "Table",
    *,
    demo_only: bool = True,
    today: date = TODAY,
) -> AccountMap:
    sources = Sources(api, reader, MappingStore(table))  # type: ignore[arg-type]
    settings = DEMO_SETTINGS if demo_only else SETTINGS
    return asyncio.run(build_account_map(sources, settings=settings, today=today))


def by_name(found: AccountMap) -> dict[str, Any]:
    return {account.name: account for account in found.accounts}


def link(table: "Table", source: Any, target: Any, action: Action) -> None:
    store = MappingStore(table)
    subject = Subject(source, action)
    store.propose(subject, "v1", target=target)
    store.validate(subject, "v1", ACTOR)
    store.mark_written(subject, "v1", target)


def test_a_rejected_opportunity_counts_only_if_linked(
    boond_api: FakeBoond, reader: MapReader, table: "Table"
) -> None:
    before = build(boond_api, reader, table)
    for summary in reader.opportunities:
        summary["LifeCycle"]["ReviewStatus"] = "Rejected"
    found = build(boond_api, reader, table)
    brisach = by_name(found)["Brisach Santé"]
    assert (brisach.status, brisach.ace) == (Status.TO_REGISTER, ())
    # O3 has no Boond company: once rejected, it is no longer counted either.
    assert before.unmapped != found.unmapped

    link(
        table,
        boond("opportunity", 2987),
        partner_central("opportunity", "O1"),
        Action.OPPORTUNITY_TO_ACE,
    )
    brisach = by_name(build(boond_api, reader, table))["Brisach Santé"]
    assert (brisach.status, brisach.ace) == (Status.ACTIVE_CO_SELL, ("O1",))


def test_demo_map_classifies_each_demo_company(
    boond_api: FakeBoond, reader: MapReader, table: "Table"
) -> None:
    found = build(boond_api, reader, table)
    assert [(a.name, a.status) for a in found.accounts] == [
        ("Brisach Santé", Status.ACTIVE_CO_SELL),
        ("Delta Mobilités", Status.ACTIVE_CO_SELL),
        ("Altiplano Énergie", Status.TO_REGISTER),
        ("Corvette Retail", Status.LEAD_TO_WORK),
        ("Eole Conseil", Status.NO_SIGNAL),
    ]
    accounts = by_name(found)
    assert accounts["Brisach Santé"].next_action == (
        "Rapprocher l'opportunité ACE O1 de son opportunité Boond"
    )
    assert accounts["Brisach Santé"].boond == ("2987",)
    assert accounts["Altiplano Énergie"].next_action == (
        "Déclarer « Migration vers Amazon Redshift » (Boond 2986) dans ACE"
    )
    assert accounts["Corvette Retail"].next_action == "Reprendre le lead eng-1 dans Boond"
    assert accounts["Corvette Retail"].leads == ("eng-1",)
    assert accounts["Eole Conseil"].next_action == (
        "Chercher une composante AWS dans « Refonte de l'intranet » (Boond 2989)"
    )
    # One ACE opportunity and one lead without a demo company; the real company is never read.
    assert found.unmapped == {
        "ace_opportunities": 1,
        "leads": 1,
        "customer_accounts": 0,
        "boond_opportunities_without_company": 0,
    }
    assert found.enrichment_updates == ()
    assert ("boond_companies_information", {"id": "9000"}) not in boond_api.calls
    assert all(
        "flags" in args
        for tool, args in boond_api.calls
        if tool.endswith("_search") and "fields" in args
    )


def test_a_linked_ace_opportunity_is_followed_until_its_close_date(
    boond_api: FakeBoond, reader: MapReader, table: "Table"
) -> None:
    link(
        table,
        boond("opportunity", 2988),
        partner_central("opportunity", "O2"),
        Action.OPPORTUNITY_TO_ACE,
    )
    delta = by_name(build(boond_api, reader, table))["Delta Mobilités"]
    assert delta.status is Status.ACTIVE_CO_SELL
    assert delta.next_action == "Suivre l'opportunité ACE O2 (étape Prospect)"
    assert delta.boond == ()  # declared: nothing left to declare
    late = by_name(build(boond_api, reader, table, today=date(2027, 2, 1)))["Delta Mobilités"]
    assert late.next_action == (
        "Mettre à jour la date de clôture de l'opportunité ACE O2, dépassée depuis le 29/01/2027"
    )


def test_a_link_to_a_closed_opportunity_reads_its_company(
    boond_api: FakeBoond, reader: MapReader, table: "Table"
) -> None:
    boond_api.opportunities["3100"] = {"title": "Ancienne affaire", "tools": []}
    boond_api.relations["3100"] = {"company": "7544"}
    link(
        table,
        boond("opportunity", 3100),
        partner_central("opportunity", "O3"),
        Action.OPPORTUNITY_TO_ACE,
    )
    eole = by_name(build(boond_api, reader, table))["Eole Conseil"]
    assert eole.status is Status.ACTIVE_CO_SELL
    assert eole.ace == ("O3",)


def test_a_link_outside_the_demo_companies_is_not_mapped(
    boond_api: FakeBoond, reader: MapReader, table: "Table"
) -> None:
    link(
        table,
        boond("opportunity", 5000),
        partner_central("opportunity", "O1"),
        Action.OPPORTUNITY_TO_ACE,
    )
    found = build(boond_api, reader, table)
    # Linked elsewhere: no match by name.
    assert by_name(found)["Brisach Santé"].status is Status.TO_REGISTER
    assert found.unmapped["ace_opportunities"] == 2


def test_a_pending_declaration_is_to_validate(
    boond_api: FakeBoond, reader: MapReader, table: "Table"
) -> None:
    MappingStore(table).propose(
        Subject(boond("opportunity", 2986), Action.OPPORTUNITY_TO_ACE), "v1"
    )
    altiplano = by_name(build(boond_api, reader, table))["Altiplano Énergie"]
    assert altiplano.next_action == (
        "Valider dans Boond la déclaration ACE proposée pour « Migration vers Amazon Redshift »"
    )


def test_a_declaration_in_progress_stays_to_register(
    boond_api: FakeBoond, reader: MapReader, table: "Table"
) -> None:
    store = MappingStore(table)
    subject = Subject(boond("opportunity", 2986), Action.OPPORTUNITY_TO_ACE)
    store.propose(subject, "v1")
    store.validate(subject, "v1", ACTOR)
    altiplano = by_name(build(boond_api, reader, table))["Altiplano Énergie"]
    assert altiplano.status is Status.TO_REGISTER
    assert altiplano.next_action == (
        "Déclaration de « Migration vers Amazon Redshift » validée : "
        "l'agent l'écrit dans ACE à son prochain passage"
    )

    store.await_confirmation(
        subject,
        "v1",
        Confirmation(boond("action", 60), "session-1", ("tooluse_1",), "2026-12-21T10:00:00Z"),
    )
    altiplano = by_name(build(boond_api, reader, table))["Altiplano Énergie"]
    assert altiplano.status is Status.TO_REGISTER
    assert altiplano.next_action == (
        "Confirmer dans Boond l'écriture dans ACE de « Migration vers Amazon Redshift »"
    )


def test_lead_decisions_change_the_next_action(
    boond_api: FakeBoond, reader: MapReader, table: "Table"
) -> None:
    store = MappingStore(table)
    subject = Subject(partner_central("lead", "eng-1"), Action.LEAD_TO_BOOND)
    store.propose(subject, "v1", target=boond("company", 7542))
    corvette = by_name(build(boond_api, reader, table))["Corvette Retail"]
    assert corvette.next_action == "Valider dans Boond la reprise du lead eng-1"

    store.refuse(subject, "v1", ACTOR)
    assert "Corvette Retail" not in by_name(build(boond_api, reader, table))


def test_a_lead_written_in_boond_is_to_qualify(
    boond_api: FakeBoond, reader: MapReader, table: "Table"
) -> None:
    link(table, partner_central("lead", "eng-1"), boond("company", 7542), Action.LEAD_TO_BOOND)
    corvette = by_name(build(boond_api, reader, table))["Corvette Retail"]
    assert corvette.next_action == "Qualifier le lead eng-1 et ouvrir l'opportunité dans Boond"


def test_a_lead_written_outside_the_demo_companies_is_not_mapped(
    boond_api: FakeBoond, reader: MapReader, table: "Table"
) -> None:
    link(table, partner_central("lead", "eng-1"), boond("company", 9000), Action.LEAD_TO_BOOND)
    found = build(boond_api, reader, table)
    assert "Corvette Retail" not in by_name(found)
    assert found.unmapped["leads"] == 2


def test_without_the_demo_flag_the_demo_map_fails(reader: MapReader, table: "Table") -> None:
    with pytest.raises(BoondReadError, match="DEMO"):
        build(FakeBoond(flags={"ACE à valider": 2}), reader, table)


def test_the_whole_boond_is_mapped_outside_demo(
    boond_api: FakeBoond, reader: MapReader, table: "Table"
) -> None:
    boond_api.company(9100, name="Inconnue SAS", website="https://www.inconnue.example")
    boond_api.company(9200, name="Fjord Assurances", website="https://www.fjord.example")
    found = build(boond_api, reader, table, demo_only=False)
    accounts = by_name(found)
    assert accounts["Société Réelle SA"].status is Status.TO_REGISTER
    # ACE customer and lead found anywhere in Boond, with no open opportunity.
    assert accounts["Inconnue SAS"].ace == ("O3",)
    assert accounts["Fjord Assurances"].leads == ("eng-2",)
    assert found.unmapped == {
        "ace_opportunities": 0,
        "leads": 0,
        "customer_accounts": 0,
        "boond_opportunities_without_company": 1,
    }
    assert found.as_dict()["scope"] == "all"


def test_a_customer_found_nowhere_stays_unmapped_outside_demo(
    boond_api: FakeBoond, reader: MapReader, table: "Table"
) -> None:
    found = build(boond_api, reader, table, demo_only=False)
    assert found.unmapped["ace_opportunities"] == 1
    assert found.unmapped["leads"] == 1


def test_opportunities_are_read_page_by_page(
    boond_api: FakeBoond, reader: MapReader, table: "Table", monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(account_sources, "PAGE_SIZE", 2)
    found = build(boond_api, reader, table)
    assert len(found.accounts) == 5
    pages = [args["page"] for tool, args in boond_api.calls if tool == "boond_opportunities_search"]
    assert pages == [1, 2]  # four open demo opportunities, two per page


def test_reading_stops_at_the_page_ceiling(
    boond_api: FakeBoond, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(account_sources, "PAGE_SIZE", 2)
    monkeypatch.setattr(account_sources, "MAX_PAGES", 1)
    found = asyncio.run(open_opportunities(boond_api, DEMO_SETTINGS, DEMO))
    assert [o.ref.id for o in found] == ["2986", "2987"]


def test_a_truncated_page_is_an_error(
    boond_api: FakeBoond, reader: MapReader, table: "Table", monkeypatch: pytest.MonkeyPatch
) -> None:
    def truncated(arguments: dict[str, Any]) -> Any:
        return result("Total: 900 opportunité(s)\n\n[#1] | state: 9\n\n[Résultats tronqués : 1/2]")

    monkeypatch.setattr(boond_api, "_boond_opportunities_search", truncated)
    with pytest.raises(BoondReadError, match="tronquée"):
        build(boond_api, reader, table)


def test_parse_row_reads_each_projected_field() -> None:
    aws = frozenset({"aws"})
    row = parse_row("12", ' | company: company#7 | state: 9 | tools: ["AWS"] | title: A | B', aws)
    assert row == BoondOpportunity(boond("opportunity", 12), boond("company", 7), 9, "A | B", True)
    bare = parse_row("13", " | company: null", aws)
    assert (bare.company, bare.state, bare.title, bare.aws) == (None, None, "", False)
    long = parse_row("14", " | title: " + "x" * 120, aws)
    assert len(long.title) == account_sources.MAX_TITLE and long.title.endswith("…")


def test_classify_lists_each_object_once() -> None:
    opportunity = BoondOpportunity(
        boond("opportunity", 1), boond("company", 7), 28, "Intranet", False
    )
    signals = Signals(opportunities=[opportunity, opportunity])
    account = classify(boond("company", 7), "Fictive SA", signals, TODAY)
    assert account.status is Status.NO_SIGNAL
    assert account.boond == ("1",)
    assert account.as_dict()["status_label"] == "Pas de signal"
    assert not Signals()


def test_a_company_reference_is_its_own_company(boond_api: FakeBoond) -> None:
    companies = Companies(boond_api, search_everywhere=False)
    assert asyncio.run(companies.of_opportunity(boond("company", 7541), {})) is None
    asyncio.run(companies.add([boond("company", 7541)]))
    found = asyncio.run(companies.of_opportunity(boond("company", 7541), {}))
    assert found == boond("company", 7541)


def test_as_dict_counts_each_status(
    boond_api: FakeBoond, reader: MapReader, table: "Table"
) -> None:
    data = build(boond_api, reader, table).as_dict()
    assert data["counts"] == {
        "active_co_sell": 2,
        "to_register": 1,
        "lead_to_work": 1,
        "account_to_activate": 0,
        "no_signal": 1,
    }
    assert data["scope"] == "flag DEMO" and data["catalog"] == "Sandbox"
    assert data["generated_on"] == "2026-12-18"
    assert data["accounts"][0]["company"] == "boond#company#7541"


def test_the_accounts_to_check_come_with_an_automatic_mapping(
    boond_api: FakeBoond, reader: MapReader, table: "Table"
) -> None:
    reader.accounts = [customer_account("cust-acc-1", status="NO_MATCH_FOUND")]
    boond_api.company(7540, name="Altiplano Énergie", website="", state=1, flags=[DEMO])
    settings = replace(DEMO_SETTINGS, push_company_states=(1,), push_automatic=True)
    sources = Sources(boond_api, reader, MappingStore(table))  # type: ignore[arg-type]
    found = asyncio.run(build_account_map(sources, settings=settings, today=TODAY))
    assert [issue.kind for issue in found.issues] == [IssueKind.AWS_UNKNOWN]
    assert found.as_dict()["account_issues"] == {"aws_unknown": 1}
    assert build(boond_api, reader, table).issues == ()


def test_the_cosell_of_each_company_feeds_its_summary(
    boond_api: FakeBoond, reader: MapReader, table: "Table"
) -> None:
    found = cosell_by_company(build(boond_api, reader, table))
    assert found[boond("company", 7541)].opportunities == ("O1 (Qualified)",)
    assert found[boond("company", 7541)].next_action.startswith("Rapprocher l'opportunité ACE O1")
    assert found[boond("company", 7542)].leads == ("eng-1",)


# ---- Cross prospects: customer accounts ----

PROMISING = enrichment(solution="HIGH", programs=("Partner Greenfield Program (PGP)",))


def test_a_promising_customer_account_makes_a_cross_prospect(
    boond_api: FakeBoond, reader: MapReader, table: "Table"
) -> None:
    boond_api.company(7546, name="Galaxie Logistique", flags=[DEMO])
    boond_api.company(7547, name="Hublot Médias", flags=[DEMO])
    reader.accounts = [
        customer_account("cust-acc-6", partner_id="BOOND-CSOC7546", aws=PROMISING),
        customer_account("cust-acc-7", partner_id="BOOND-CSOC7547"),  # not promising
        customer_account("cust-acc-4", partner_id="BOOND-CSOC7544", aws=PROMISING),
        customer_account("cust-acc-1", partner_id="BOOND-CSOC7541"),
        customer_account("cust-acc-9", partner_id="BOOND-CSOC9000", aws=PROMISING),
    ]

    found = build(boond_api, reader, table)

    accounts = by_name(found)
    assert [a.name for a in found.of(Status.ACCOUNT_TO_ACTIVATE)] == [
        "Eole Conseil",
        "Galaxie Logistique",
    ]
    assert accounts["Galaxie Logistique"].next_action == (
        "Ouvrir une piste de co-sell : AWS juge le compte client cust-acc-6 prometteur "
        "(score de solution High, programme Partner Greenfield Program (PGP))"
    )
    assert accounts["Eole Conseil"].next_action == (
        "Proposer une composante AWS dans « Refonte de l'intranet » (Boond 2989) : "
        "AWS juge le compte prometteur (score de solution High, programme Partner "
        "Greenfield Program (PGP))"
    )
    assert accounts["Eole Conseil"].as_dict()["customer_accounts"] == ["cust-acc-4"]
    # A customer account does not lower a stronger status; a dull one adds no company.
    assert accounts["Brisach Santé"].status is Status.ACTIVE_CO_SELL
    assert accounts["Brisach Santé"].customer_accounts == ("cust-acc-1",)
    assert accounts["Brisach Santé"].aws_reasons == ()
    assert "Hublot Médias" not in accounts
    assert found.unmapped["customer_accounts"] == 1  # 9000 is outside the demo companies
    assert found.as_dict()["counts"]["account_to_activate"] == 2


def test_an_account_without_boond_reference_is_linked_or_matched(
    boond_api: FakeBoond, reader: MapReader, table: "Table"
) -> None:
    link(
        table,
        boond("company", 7543),
        partner_central("account", "cust-acc-3"),
        Action.ACCOUNT_MAPPING,
    )
    reader.accounts = [
        customer_account("cust-acc-3", partner_id="CRM-3", company="Autre nom"),
        customer_account(
            "cust-acc-2",
            partner_id="",
            company="Corvette Retail",
            website="https://www.corvette-retail.example",
        ),
        customer_account("cust-acc-8", partner_id="", company="Introuvable SARL"),
    ]

    found = build(boond_api, reader, table)

    accounts = by_name(found)
    assert accounts["Delta Mobilités"].customer_accounts == ("cust-acc-3",)
    assert accounts["Corvette Retail"].customer_accounts == ("cust-acc-2",)
    assert found.unmapped["customer_accounts"] == 1


def test_an_account_linked_outside_the_scope_is_not_matched_again(
    boond_api: FakeBoond, reader: MapReader, table: "Table"
) -> None:
    link(
        table,
        boond("company", 9000),
        partner_central("account", "cust-acc-2"),
        Action.ACCOUNT_MAPPING,
    )
    reader.accounts = [
        customer_account(
            "cust-acc-2",
            partner_id="",
            company="Corvette Retail",
            website="https://www.corvette-retail.example",
        )
    ]
    found = build(boond_api, reader, table)
    assert by_name(found)["Corvette Retail"].customer_accounts == ()
    assert found.unmapped["customer_accounts"] == 1


def test_an_account_naming_a_company_deleted_from_boond_is_unmapped(
    boond_api: FakeBoond, reader: MapReader, table: "Table"
) -> None:
    boond_api.company(9300, name="Ibis Transports")
    reader.accounts = [
        customer_account("cust-acc-5", partner_id="BOOND-CSOC404", aws=PROMISING),
        customer_account("cust-acc-6", partner_id="BOOND-CSOC9300", aws=PROMISING),
    ]
    found = build(boond_api, reader, table, demo_only=False)
    assert found.unmapped["customer_accounts"] == 1
    assert all(account.company.id != "404" for account in found.accounts)
    assert by_name(found)["Ibis Transports"].status is Status.ACCOUNT_TO_ACTIVATE


def test_other_failures_to_read_a_company_are_raised(boond_api: FakeBoond) -> None:
    companies = Companies(boond_api, search_everywhere=True)

    async def broken(ref: Any) -> Any:
        raise ValueError("inattendu")

    companies._read = broken  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="inattendu"):
        asyncio.run(companies.add_readable([boond("company", 1)]))


def noted(table: "Table", on: str, subject: Any, company: int, tracked: Any) -> None:
    """Enrichment note posted on ``on`` (first enrichment, or change of the previous one)."""
    snapshots = EnrichmentSnapshots(table, clock=lambda: on)
    reading = Reading(subject, boond("company", company), tracked, "v")
    snapshots.claim(reading, snapshots.get(subject))


def test_the_enrichment_notes_of_the_week_come_with_the_map(
    boond_api: FakeBoond, reader: MapReader, table: "Table"
) -> None:
    account = partner_central("account", "cust-acc-1")
    noted(table, "2026-12-16T08:00:00+00:00", account, 7541, {"solution": "Medium"})
    noted(table, "2026-12-17T08:00:00+00:00", account, 7541, {"solution": "High"})
    old = partner_central("account", "cust-acc-3")
    noted(table, "2026-12-01T08:00:00+00:00", old, 7540, {})  # more than 7 days ago
    outside = partner_central("lead", "eng-9")
    noted(table, "2026-12-17T08:00:00+00:00", outside, 9000, {})  # not a demo company

    found = build(boond_api, reader, table)

    (update,) = found.enrichment_updates
    assert update.as_dict() == {
        "company": "boond#company#7541",
        "name": "Brisach Santé",
        "subject": "compte client cust-acc-1",
        "on": "2026-12-17",
        "changes": ["Score de solution : Medium → High"],
    }
    assert found.as_dict()["enrichment_updates"][0]["name"] == "Brisach Santé"


def test_a_note_about_a_company_deleted_since_is_left_out(
    boond_api: FakeBoond, reader: MapReader, table: "Table"
) -> None:
    noted(table, "2026-12-17T08:00:00+00:00", partner_central("lead", "eng-9"), 404, {})
    noted(table, "2026-12-17T08:00:00+00:00", partner_central("lead", "eng-8"), 9000, {})
    found = build(boond_api, reader, table, demo_only=False)
    assert [u.name for u in found.enrichment_updates] == ["Société Réelle SA"]
    assert found.enrichment_updates[0].changes == ("Premier enrichissement AWS",)


def test_an_account_names_the_managers_of_the_company_and_of_its_open_opportunities(
    boond_api: FakeBoond, reader: MapReader, table: "Table"
) -> None:
    boond_api.company_managers["7540"] = "12"
    boond_api.relations["2986"]["mainManager"] = "15"
    boond_api.relations["2989"]["mainManager"] = "12"
    found = build(boond_api, reader, table)
    accounts = by_name(found)
    assert accounts["Altiplano Énergie"].managers == ("12", "15")
    assert (accounts["Altiplano Énergie"].owner, accounts["Eole Conseil"].owner) == ("12", None)
    declared = {o.ref.id: o.manager for o in found.to_declare}
    assert declared["2986"] == boond("resource", 15)
    assert "2989" not in declared  # no AWS component
    assert accounts["Eole Conseil"].managers == ("12",)
    assert accounts["Brisach Santé"].managers == ()
    assert accounts["Altiplano Énergie"].as_dict()["managers"] == ["12", "15"]
