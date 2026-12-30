import asyncio
from datetime import date
from typing import Any

import pytest
from boond_fakes import FakeBoond, result

from boond_partner_central.ace_draft import (
    DEFAULT_SOLUTION,
    AceChoices,
    AceDraft,
    BoondFacts,
    Contact,
    Customer,
    country_code,
    opportunity_ref,
    plain_text,
    read_facts,
    website_url,
)
from boond_partner_central.boond_records import BoondReadError
from boond_partner_central.mappings import boond

TODAY = date(2026, 12, 17)
OPPORTUNITY = boond("opportunity", 2986)
CHOICES = AceChoices(
    industry="Energy - Power and Utilities",
    use_case="AI Machine Learning and Analytics",
    monthly_aws_spend=8000,
)
CUSTOMER = Customer("Altiplano Énergie", "altiplano-energie.example", "Lyon", "69002", "France")
CONTACT = Contact("Inès", "Morel", "ines.morel@altiplano-energie.example", "DSI")
FACTS = BoondFacts(
    opportunity=OPPORTUNITY,
    title="Plateforme data sur AWS",
    description="Centraliser les données de production pour prévoir la demande.",
    closing_date="2027-03-15",
    customer=CUSTOMER,
    contact=CONTACT,
)
COMPANY = {
    "name": "Altiplano Énergie",
    "website": "https://altiplano-energie.example",
    "town": "Lyon",
    "postcode": "69002",
    "country": "France",
}
PERSON = {
    "firstName": "Inès",
    "lastName": "Morel",
    "email1": "Ines.Morel@Altiplano-Energie.example",
    "function": "DSI",
}


def run(coroutine: Any) -> Any:
    return asyncio.run(coroutine)


def draft(facts: BoondFacts = FACTS, choices: AceChoices = CHOICES) -> AceDraft:
    return AceDraft(facts, choices, "Sandbox")


def with_facts(**changes: Any) -> BoondFacts:
    return BoondFacts(**{**FACTS.__dict__, **changes})


def test_a_complete_draft_has_no_problem_and_the_create_request() -> None:
    assert draft().problems(TODAY) == []
    assert draft().payload() == {
        "Catalog": "Sandbox",
        "PartnerOpportunityIdentifier": "AO2986",
        "OpportunityType": "Net New Business",
        "NationalSecurity": "No",
        "PrimaryNeedsFromAws": ["Co-Sell - Technical Consultation"],
        "Marketing": {"Source": "None"},
        "Customer": {
            "Account": {
                "CompanyName": "Altiplano Énergie",
                "Industry": "Energy - Power and Utilities",
                "WebsiteUrl": "https://altiplano-energie.example",
                "Address": {"CountryCode": "FR", "City": "Lyon", "PostalCode": "69002"},
            },
            "Contacts": [
                {
                    "Email": "ines.morel@altiplano-energie.example",
                    "FirstName": "Inès",
                    "LastName": "Morel",
                    "BusinessTitle": "DSI",
                }
            ],
        },
        "Project": {
            "Title": "Plateforme data sur AWS",
            "CustomerBusinessProblem": FACTS.description,
            "CustomerUseCase": "AI Machine Learning and Analytics",
            "OtherSolutionDescription": DEFAULT_SOLUTION,
            "DeliveryModels": ["Professional Services"],
            "ExpectedCustomerSpend": [
                {
                    "Amount": "8000",
                    "CurrencyCode": "USD",
                    "Frequency": "Monthly",
                    "TargetCompany": "AWS",
                }
            ],
            "SalesActivities": ["Initialized discussions with customer"],
        },
        "LifeCycle": {"Stage": "Prospect", "TargetCloseDate": "2027-03-15"},
    }


def test_the_seller_sees_every_field_but_the_catalog() -> None:
    lines = draft().lines()
    assert lines[0] == "Brouillon ACE (catalog Sandbox) :"
    assert "- Customer.Account.CompanyName : Altiplano Énergie" in lines
    assert "- Project.ExpectedCustomerSpend[1].Amount : 8000" in lines
    assert not [line for line in lines if "Catalog :" in line]


@pytest.mark.parametrize(
    ("facts", "problem"),
    [
        (with_facts(customer=None), "aucune société"),
        (with_facts(title=""), "titre de l'opportunité Boond manquant"),
        (with_facts(title="x" * 256), "titre de l'opportunité Boond trop long"),
        (with_facts(description="Trop court."), "description de l'opportunité Boond trop courte"),
        (
            with_facts(description="Data engineer pour le lakehouse. TJM de vente : 450 €"),
            "description de l'opportunité Boond : contient un prix",
        ),
        (with_facts(title="Data engineer, TJM 450"), "titre de l'opportunité Boond : contient"),
        (with_facts(closing_date=""), "date de clôture visée manquante"),
        (with_facts(closing_date="15/03/2027"), "date de clôture visée illisible"),
        (with_facts(closing_date="2026-12-01"), "date de clôture visée passée (2026-12-01)"),
        (with_facts(customer=Customer("", "a.example", "", "", "FR")), "nom de la société"),
        (
            with_facts(customer=Customer("x" * 121, "a.example", "", "", "FR")),
            "nom de la société Boond trop long",
        ),
        (with_facts(customer=Customer("A", "", "", "", "FR")), "site web de la société manquant"),
        (
            with_facts(customer=Customer("A", "a.example", "", "", "")),
            "pays de la société manquant",
        ),
        (
            with_facts(customer=Customer("A", "a.example", "", "", "Atlantide")),
            "pays de la société inconnu",
        ),
    ],
)
def test_what_ace_needs_is_checked(facts: BoondFacts, problem: str) -> None:
    problems = draft(facts).problems(TODAY)
    assert len(problems) == 1 and problems[0].startswith(problem), problems


@pytest.mark.parametrize(
    ("changes", "problem"),
    [
        ({"industry": "Énergie"}, "secteur inconnu d'ACE : 'Énergie'"),
        ({"use_case": "Data"}, "cas d'usage inconnu"),
        ({"delivery_models": ("Régie",)}, "modèle de livraison inconnu"),
        ({"delivery_models": ()}, "modèle de livraison : au moins une valeur"),
        ({"sales_activities": ("Démo",)}, "activité commerciale inconnu"),
        ({"sales_activities": ()}, "activité commerciale : au moins une valeur"),
        ({"primary_needs": ("Aide",)}, "besoin d'AWS inconnu"),
        ({"primary_needs": ()}, "besoin d'AWS : au moins une valeur"),
        ({"opportunity_type": "New"}, "type d'opportunité inconnu"),
        ({"monthly_aws_spend": 0}, "dépense AWS mensuelle hors bornes"),
        ({"monthly_aws_spend": 10_000_001}, "dépense AWS mensuelle hors bornes"),
    ],
)
def test_claude_choices_come_from_ace_lists(changes: dict[str, Any], problem: str) -> None:
    choices = AceChoices(**{**CHOICES.__dict__, **changes})
    (found,) = choices.problems()
    assert found.startswith(problem)
    assert draft(choices=choices).problems(TODAY)[0].startswith(problem)


def test_choices_are_kept_as_codes_and_read_back() -> None:
    item = CHOICES.as_item()
    assert item == {
        "industry": "Energy - Power and Utilities",
        "use_case": "AI Machine Learning and Analytics",
        "monthly_aws_spend": 8000,
        "delivery_models": ["Professional Services"],
        "sales_activities": ["Initialized discussions with customer"],
        "primary_needs": ["Co-Sell - Technical Consultation"],
        "opportunity_type": "Net New Business",
    }
    assert AceChoices.from_item(item) == CHOICES


def test_optional_fields_are_left_out_when_boond_has_none() -> None:
    bare = with_facts(customer=Customer("A", "a.example", "", "", "fr"), contact=None)
    account = draft(bare).payload()["Customer"]
    assert account == {
        "Account": {
            "CompanyName": "A",
            "Industry": CHOICES.industry,
            "WebsiteUrl": "https://a.example",
            "Address": {"CountryCode": "FR"},
        }
    }


@pytest.mark.parametrize(
    "contact",
    [
        Contact("Inès", "", "ines@a.example", "DSI"),
        Contact("Inès", "Morel", "pas-un-email", "DSI"),
    ],
)
def test_a_contact_without_name_or_valid_email_is_left_out(contact: Contact) -> None:
    assert "Contacts" not in draft(with_facts(contact=contact)).payload()["Customer"]


def test_contact_fields_are_trimmed_to_ace_limits() -> None:
    contact = Contact("", "Morel", "ines@a.example", "x" * 90)
    (sent,) = draft(with_facts(contact=contact)).payload()["Customer"]["Contacts"]
    assert sent == {"Email": "ines@a.example", "LastName": "Morel", "BusinessTitle": "x" * 80}


@pytest.mark.parametrize(
    ("country", "code"),
    [
        ("France", "FR"),
        (" france ", "FR"),
        ("FR", "FR"),
        ("be", "BE"),
        ("États-Unis", "US"),
        ("Atlantide", None),
        ("ZZ", None),
    ],
)
def test_boond_countries_become_iso_codes(country: str, code: str | None) -> None:
    assert country_code(country) == code


@pytest.mark.parametrize(
    ("website", "url"),
    [("a.example", "https://a.example"), ("http://a.example", "http://a.example"), ("", "")],
)
def test_websites_get_a_scheme(website: str, url: str) -> None:
    assert website_url(website) == url


def test_boond_html_becomes_plain_text() -> None:
    assert plain_text("<p>Centraliser&nbsp;les <b>données</b></p>\n<br />de production") == (
        "Centraliser les données de production"
    )


def test_partner_identifiers_lead_back_to_boond() -> None:
    assert opportunity_ref("AO2986") == OPPORTUNITY
    with pytest.raises(ValueError, match="identifiant partenaire inattendu"):
        opportunity_ref("O2986")


def test_facts_are_read_from_boond() -> None:
    boond_api = FakeBoond()
    boond_api.opportunity_details(
        2986,
        company=COMPANY,
        contact=PERSON,
        title=" Plateforme data sur AWS ",
        description="<p>Centraliser les données de production pour prévoir la demande.</p>",
        closingDate="2027-03-15",
    )
    facts = run(read_facts(boond_api, OPPORTUNITY))
    assert facts == BoondFacts(
        opportunity=OPPORTUNITY,
        title="Plateforme data sur AWS",
        description="Centraliser les données de production pour prévoir la demande.",
        closing_date="2027-03-15",
        customer=Customer(
            "Altiplano Énergie", "https://altiplano-energie.example", "Lyon", "69002", "France"
        ),
        contact=CONTACT,
    )
    assert [tool for tool, _ in boond_api.calls] == [
        "boond_opportunities_information",
        "boond_companies_information",
        "boond_contacts_information",
    ]


def test_an_opportunity_without_company_nor_contact_reads_only_itself() -> None:
    boond_api = FakeBoond()
    boond_api.opportunity_details(2986, title="Seule", closingDate=None)
    facts = run(read_facts(boond_api, OPPORTUNITY))
    assert (facts.customer, facts.contact, facts.closing_date) == (None, None, "")


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (
            result("BoondManager API 404", error=True),
            "boond_opportunities_information : BoondManager API 404",
        ),
        (result("", error=True), "sans message"),
        (result("pas du json"), "réponse illisible"),
        (result("[1, 2]"), "réponse illisible"),
    ],
)
def test_boond_failures_are_reported(
    answer: Any, message: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    boond_api = FakeBoond()
    monkeypatch.setattr(boond_api, "_boond_opportunities_information", lambda arguments: answer)
    with pytest.raises(BoondReadError, match=message):
        run(read_facts(boond_api, OPPORTUNITY))
