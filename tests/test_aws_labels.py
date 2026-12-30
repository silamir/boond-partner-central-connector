import pytest

from boond_partner_central.aws_labels import (
    CHANNELS,
    COUNTRY_NAMES,
    SEGMENTS,
    ZONES,
    in_words,
)
from boond_partner_central.customer_accounts import AccountEnrichment
from boond_partner_central.leads import Enrichment


@pytest.mark.parametrize(
    ("labels", "value", "shown"),
    [
        (SEGMENTS, "ENT", "grande entreprise"),
        (ZONES, "HCLS", "santé et sciences de la vie"),
        (COUNTRY_NAMES, "fr", "France"),
        (CHANNELS, "Email", "e-mail"),
        (SEGMENTS, "CSD", "CSD"),
        (COUNTRY_NAMES, "France", "France"),
        (ZONES, "", ""),
    ],
)
def test_known_codes_are_put_in_words(labels: dict[str, str], value: str, shown: str) -> None:
    assert in_words(labels, value) == shown


def test_notes_show_words_not_codes() -> None:
    account = AccountEnrichment(industry="Healthcare", segment="STRAT", geo="HCLS", country="SG")
    assert account.lines() == [
        "Profil du compte : Healthcare, compte stratégique pour AWS",
        "Zone AWS : santé et sciences de la vie, Singapour",
    ]
    assert Enrichment(segment="ENT", channel="CALL").lines() == [
        "Profil du compte : grande entreprise",
        "Canal recommandé par AWS : appel",
    ]
