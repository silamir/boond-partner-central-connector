"""Fuzz the company matching: websites, e-mails, SIRENs and names typed by people.

These values come from Boond and Partner Central as free text. Whatever they hold, the
matching must not crash a run, and what it returns must keep its shape: an ASCII
domain, a nine-digit SIREN, a confidence between 0 and 1.

Atheris only ships wheels for Linux x86-64; the ``fuzz`` group installs it there only:

    uv sync --group fuzz
    uv run python fuzz/fuzz_matching.py -max_total_time=60

A crash leaves a ``crash-<sha1>`` file: replay it with
``uv run python fuzz/fuzz_matching.py crash-<sha1>``.
"""

import sys

import atheris

with atheris.instrument_imports():
    from boond_partner_central.matching import (
        FLOOR,
        CompanyFacts,
        name_similarity,
        ranked,
        registrable_domain,
        score,
        siren_of,
    )

MAX_FIELD: int = 80
"""Characters per field: a company name or a website is rarely longer."""


def _text(data: atheris.FuzzedDataProvider) -> str:
    value: str = data.ConsumeUnicodeNoSurrogates(data.ConsumeIntInRange(0, MAX_FIELD))
    return value


def _company(data: atheris.FuzzedDataProvider) -> CompanyFacts:
    return CompanyFacts(
        name=_text(data),
        website=_text(data),
        emails=tuple(_text(data) for _ in range(data.ConsumeIntInRange(0, 3))),
        legal_id=_text(data),
        country=_text(data),
    )


def test_one_input(raw: bytes) -> None:
    data = atheris.FuzzedDataProvider(raw)
    first, second = _company(data), _company(data)

    for value in (first.website, *first.emails):
        domain = registrable_domain(value)
        assert domain is None or (domain.isascii() and domain == domain.lower()), domain

    siren = siren_of(first.legal_id)
    assert siren is None or (len(siren) == 9 and siren.isascii() and siren.isdigit()), siren

    assert 0.0 <= name_similarity(first.name, second.name) <= 1.0

    found = score(first, second)
    assert 0.0 <= found.value <= 1.0 and found.reasons, found
    assert all(c.score.value >= FLOOR for c in ranked(first, [("other", second)]))


def main() -> None:
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
