"""Customer accounts and their AWS enrichment: fictitious companies."""

import pytest
from account_fakes import customer_account, enrichment

from boond_partner_central.customer_accounts import (
    AccountEnrichment,
    CustomerAccount,
    company_of,
    partner_account_id,
    score_label,
)
from boond_partner_central.mappings import boond, partner_central


def test_an_enriched_account_is_read_from_a_search_summary() -> None:
    aws = enrichment(
        planning="QUALIFIED", programs=("Partner Greenfield Program (PGP)",), solution="HIGH"
    )
    account = CustomerAccount.from_payload(
        customer_account(website="https://www.altiplano-energie.example", aws=aws)
    )
    assert account.ref == partner_central("account", "cust-acc-1")
    assert account.version == "2026-12-02T10:00:00+00:00"
    assert account.boond_company() == boond("company", "7540")
    assert account.facts.name == "Altiplano Énergie"
    assert account.facts.country == "FR"
    assert account.promising
    assert account.enrichment.reasons() == [
        "éligible au plan de compte avec AWS",
        "score de solution High",
        "programme Partner Greenfield Program (PGP)",
    ]
    assert account.lines() == [
        "Compte client Partner Central cust-acc-1",
        "Statut AWS : client reconnu par AWS",
        "Plan de compte avec AWS : éligible",
        "Scores AWS : solution High",
        "Programmes éligibles : Partner Greenfield Program (PGP)",
        "Catégorie de solution : Data & Analytics",
        "Profil du compte : Manufacturing, PME",
        "Zone AWS : Europe, Moyen-Orient et Afrique, France",
    ]
    assert account.tracked() == {
        "status": "client reconnu par AWS",
        "planning": "éligible",
        "solution": "High",
        "marketplace": "",
        "programs": ["Partner Greenfield Program (PGP)"],
        "category": "Data & Analytics",
        "segment": "SMB",
    }


def test_get_customer_account_names_the_qualification_differently() -> None:
    payload = {
        "Id": "cust-acc-2",
        "EnrichmentStatus": "ENRICHED",
        "LastModifiedDate": "2026-12-26T13:39:34+00:00",
        "PartnerAccountIdentifier": "boond-csoc12",
        "Account": {"CompanyName": "Brisach Santé", "Domain": "brisach-sante.example"},
        "AwsEnrichment": {
            **enrichment(planning="NOT_QUALIFIED", marketplace="Low", get_format=True),
            "Insights": {
                "SolutionScore": "MEDIUM",
                "SolutionCategory": "Security",
                "SolutionSubCategory": "Identity",
            },
        },
    }
    account = CustomerAccount.from_payload(payload)
    assert account.enrichment.planning_label == "non éligible"
    assert not account.promising
    assert account.boond_company() == boond("company", "12")  # case is ignored
    assert account.facts.website == "brisach-sante.example"
    assert "Catégorie de solution : Security (Identity)" in account.lines()


def test_an_account_without_match_or_in_duplicate_shows_no_enrichment() -> None:
    unknown = CustomerAccount.from_payload(customer_account(status="NO_MATCH_FOUND"))
    assert not unknown.promising
    assert unknown.lines() == [
        "Compte client Partner Central cust-acc-1",
        "Statut AWS : client inconnu d'AWS",
    ]
    duplicate = CustomerAccount.from_payload(
        customer_account("cust-acc-9", status="ACTION_REQUIRED", existing="cust-acc-1")
    )
    assert duplicate.duplicate_of == "cust-acc-1"
    assert duplicate.lines()[1] == (
        "Statut AWS : doublon d'un autre compte client (cust-acc-1), "
        "à fusionner dans Partner Central"
    )
    created = CustomerAccount.from_payload(
        {"Id": "cust-acc-3", "Status": "PENDING", "CreatedDate": "2026-12-26T10:00:00+00:00"}
    )
    assert created.status_label == "rapprochement en cours chez AWS"
    assert created.version == "2026-12-26T10:00:00+00:00"
    assert CustomerAccount.from_payload({"Id": "x", "EnrichmentStatus": "NEW"}).status_label == (
        "new"
    )


def test_an_empty_enrichment_says_so() -> None:
    empty = AccountEnrichment.from_payload(None)
    assert empty.empty
    assert empty.lines() == ["Enrichissement AWS : aucun pour ce compte"]
    assert not empty.promising
    program = AccountEnrichment(programs=("Pioneer Credits Program",))
    assert program.promising
    assert program.reasons() == ["programme Pioneer Credits Program"]


@pytest.mark.parametrize(
    ("partner_id", "expected"),
    [
        ("BOOND-CSOC7540", "7540"),
        ("boond-csoc7540", "7540"),
        ("BOOND-CSOC", None),
        ("BOOND-CSOCabc", None),
        ("CRM-123", None),
        ("", None),
    ],
)
def test_the_partner_identifier_names_the_boond_company(
    partner_id: str, expected: str | None
) -> None:
    found = company_of(partner_id)
    assert (found.id if found else None) == expected


def test_no_prefix_links_nothing() -> None:
    assert company_of("BOOND-CSOC1", prefix="") is None


def test_the_partner_identifier_of_a_company() -> None:
    assert partner_account_id(boond("company", 7540)) == "BOOND-CSOC7540"
    assert partner_account_id(boond("company", 1), prefix="SIL-") == "SIL-1"
    with pytest.raises(ValueError, match="société Boond"):
        partner_account_id(boond("opportunity", 1))


def test_scores_are_shown_with_one_case() -> None:
    assert [score_label(v) for v in ("HIGH", "High", " medium ", "")] == [
        "High",
        "High",
        "Medium",
        "",
    ]
