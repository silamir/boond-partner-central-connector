"""Company and contact matching: tricky cases.

Names, domains and numbers are fictitious; the SIRENs pass the Luhn check.
"""

import pytest

from boond_partner_central.matching import (
    FLOOR,
    THRESHOLD,
    CompanyFacts,
    Person,
    name_similarity,
    normalize_name,
    ranked,
    registrable_domain,
    same_person,
    score,
    siren_of,
)

SIREN_A = "123456782"
SIREN_B = "987654324"
SIRET_A = "12345678200002"
VAT_A = "FR11123456782"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Altiplano Énergie SAS", "altiplano energie"),
        ("ALTIPLANO ENERGIE", "altiplano energie"),
        ("Brisach Santé S.A.S.", "brisach sante"),
        ("Delta Mobilités, S.A", "delta mobilites"),
        ("Fictive Industries GmbH", "fictive industries"),
        ("Acme Ltd.", "acme"),
        ("SAS", "sas"),
    ],
)
def test_normalize_name_drops_accents_punctuation_and_legal_forms(name: str, expected: str) -> None:
    assert normalize_name(name) == expected


def test_name_similarity() -> None:
    assert name_similarity("Altiplano Énergie SAS", "ALTIPLANO ENERGIE") == 1.0
    assert name_similarity("Altiplano Energie", "Altiplano Energies") >= 0.85
    assert name_similarity("Altiplano Energie", "Brisach Santé") < 0.5
    assert name_similarity("", "Acme") == 0.0


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://www.acme-fictive.fr/contact", "acme-fictive.fr"),
        ("fr.acme-fictive.com", "acme-fictive.com"),
        ("jane.doe@sales.acme-fictive.com", "acme-fictive.com"),
        ("https://shop.acme-fictive.co.uk", "acme-fictive.co.uk"),
        ("acme-fictive.co.uk", "acme-fictive.co.uk"),
        ("co.uk", None),
        ("localhost", None),
        ("pas un domaine", None),
        ("", None),
        # Typed by hand in Boond: urlsplit rejects them, the match goes on without a domain.
        ("http://[", None),
        ("www.acme\uff0ffictive.fr", None),  # full-width solidus, a "/" once normalized
    ],
)
def test_registrable_domain(value: str, expected: str | None) -> None:
    assert registrable_domain(value) == expected


@pytest.mark.parametrize(
    ("legal_id", "expected"),
    [
        (SIREN_A, SIREN_A),
        ("123 456 782", SIREN_A),
        (SIRET_A, SIREN_A),
        ("123 456 782 00002", SIREN_A),
        (VAT_A, SIREN_A),
        ("123456789", None),
        ("12345678200003", None),
        ("DE123456789", None),
        ("", None),
        # Digits that are not ASCII: superscripts, Arabic-Indic digits of SIREN_A.
        ("12345678\u00b2", None),
        ("\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668\u0662", None),
        ("FR11\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668\u0662", None),
    ],
)
def test_siren_of(legal_id: str, expected: str | None) -> None:
    assert siren_of(legal_id) == expected


def test_same_siren_is_certain_whatever_the_name() -> None:
    found = score(
        CompanyFacts("Fictive Holding", legal_id=SIRET_A),
        CompanyFacts("FH Groupe", legal_id=VAT_A),
    )
    assert found.value == 0.99
    assert found.certain


def test_subsidiaries_with_different_sirens_are_not_candidates() -> None:
    parent = CompanyFacts("Acme Fictive", website="acme-fictive.com", legal_id=SIREN_A)
    subsidiary = CompanyFacts("Acme Fictive", website="fr.acme-fictive.com", legal_id=SIREN_B)
    found = score(parent, subsidiary)
    assert found.value < FLOOR
    assert "SIREN différents" in found.reasons[0]


def test_same_domain_and_close_name_is_certain() -> None:
    found = score(
        CompanyFacts("Altiplano Énergie SAS", website="https://www.altiplano-fictive.fr"),
        CompanyFacts("ALTIPLANO ENERGIE", emails=("contact@altiplano-fictive.fr",)),
    )
    assert found.certain
    assert "même domaine altiplano-fictive.fr" in found.reasons


def test_same_domain_with_another_name_needs_confirmation() -> None:
    found = score(
        CompanyFacts("Brisach Santé", website="brisach-fictive.fr"),
        CompanyFacts("Groupe Hospitalier du Rhin", website="www.brisach-fictive.fr"),
    )
    assert FLOOR <= found.value < THRESHOLD


def test_generic_mail_domains_prove_nothing() -> None:
    lead = CompanyFacts("Martin Conseil", emails=("martin.conseil.fictif@gmail.com",))
    other = CompanyFacts("Durand Formation", emails=("durand.formation.fictif@gmail.com",))
    assert lead.domains == frozenset()
    assert score(lead, other).value < FLOOR


def test_homonym_without_domain_needs_confirmation() -> None:
    found = score(CompanyFacts("Dupont Industrie SA"), CompanyFacts("Dupont Industrie SARL"))
    assert FLOOR <= found.value < THRESHOLD
    assert "homonyme possible" in found.reasons[-1]


def test_homonym_with_another_domain_is_never_certain() -> None:
    found = score(
        CompanyFacts("Dupont Industrie", website="dupont-industrie-fictive.fr"),
        CompanyFacts("Dupont Industrie", website="dupont-fictive.com"),
    )
    assert FLOOR <= found.value < THRESHOLD
    assert "domaines différents" in found.reasons


def test_homonym_in_another_country_is_not_a_candidate() -> None:
    found = score(
        CompanyFacts("Dupont Industrie", website="dupont-industrie-fictive.fr", country="FR"),
        CompanyFacts("Dupont Industrie", website="dupont-fictive.be", country="BE"),
    )
    assert found.value < FLOOR
    assert found.reasons[-1] == "pays différents"


def test_close_names_without_domain() -> None:
    close = score(CompanyFacts("Altiplano Energie"), CompanyFacts("Altiplano Energies"))
    far = score(CompanyFacts("Altiplano Energie"), CompanyFacts("Brisach Santé"))
    assert FLOOR <= close.value < THRESHOLD
    assert far.value < FLOOR


def test_different_domains_and_different_names() -> None:
    found = score(
        CompanyFacts("Altiplano Energie", website="altiplano-fictive.fr"),
        CompanyFacts("Brisach Santé", website="brisach-fictive.fr"),
    )
    assert found.value < FLOOR


def test_ranked_keeps_candidates_above_the_floor_best_first() -> None:
    lead = CompanyFacts("Altiplano Énergie", website="altiplano-fictive.fr")
    found = ranked(
        lead,
        [
            ("far", CompanyFacts("Brisach Santé", website="brisach-fictive.fr")),
            ("homonym", CompanyFacts("Altiplano Energie")),
            ("same", CompanyFacts("ALTIPLANO ENERGIE SAS", website="www.altiplano-fictive.fr")),
        ],
    )
    assert [candidate.key for candidate in found] == ["same", "homonym"]
    assert found[0].score.certain
    assert not found[1].score.certain


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        (
            Person("Jane", "Doe", "Jane.Doe@acme-fictive.fr"),
            Person("J", "D", "jane.doe@acme-fictive.fr"),
            True,
        ),
        (
            Person("Jane", "Doe", "jane@acme-fictive.fr"),
            Person("Jane", "Doe", "jdoe@acme-fictive.fr"),
            False,
        ),
        (Person("Jane", "Doé"), Person("JANE", "DOE", "jane.doe@acme-fictive.fr"), True),
        (Person("Jane", "Doe"), Person("John", "Doe"), False),
        (Person("", ""), Person("", ""), False),
    ],
)
def test_same_person(first: Person, second: Person, expected: bool) -> None:
    assert same_person(first, second) is expected
