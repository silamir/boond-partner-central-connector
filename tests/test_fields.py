from typing import Any

import pytest

from boond_partner_central.fields import draft_gaps, unwrap_payload


@pytest.mark.parametrize(
    ("parameters", "fields"),
    [
        ({"payload": {"Title": "Data"}}, {"Title": "Data"}),
        ({"payload": "brut"}, {"payload": "brut"}),
        ({"payload": {"Title": "Data"}, "Identifier": "O1"}, None),
        ("brut", "brut"),
    ],
)
def test_only_a_lone_payload_object_is_unwrapped(parameters: Any, fields: Any) -> None:
    assert unwrap_payload(parameters) == (parameters if fields is None else fields)


def test_draft_gaps_are_titled_even_when_there_are_none() -> None:
    assert draft_gaps({"A": 1}, {"A": 1}) == [
        "Aucun écart avec le brouillon validé (validation n° 1).",
        "",
    ]
    assert draft_gaps({"A": 1}, {}) == [
        "Écarts avec le brouillon validé (validation n° 1) :",
        "- retiré : A (1)",
        "",
    ]
