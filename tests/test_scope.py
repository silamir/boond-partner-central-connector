"""Scope of the proposals: fictitious records."""

import asyncio
from collections.abc import Coroutine
from typing import Any

import pytest
from boond_fakes import FakeBoond

from boond_partner_central import scope as module
from boond_partner_central.boond_records import BoondReadError
from boond_partner_central.mappings import Ref, boond, partner_central
from boond_partner_central.scope import Perimeter
from boond_partner_central.settings import Scope


def run[T](coroutine: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coroutine)


@pytest.fixture
def boond_api() -> FakeBoond:
    api = FakeBoond({"Pilote": 9})
    for ident, manager, agency, flags in (
        (1, 10, 1, [9]),
        (2, 10, 2, []),
        (3, 11, 1, [9]),
        (4, None, None, []),
    ):
        api.opportunities[str(ident)] = {
            "title": f"Opportunité {ident}",
            "tools": ["aws"],
            "manager": manager,
            "agency": agency,
            "flags": flags,
        }
    api.company(50, name="Altiplano Énergie", manager=10)
    api.company(51, name="Société Hexagone", manager=11)
    return api


def inside(api: FakeBoond, scope: Scope, kind: str = "opportunity") -> list[int]:
    perimeter = Perimeter(api, scope)
    idents = (1, 2, 3, 4) if kind == "opportunity" else (50, 51)

    async def found() -> list[int]:
        return [i for i in idents if await perimeter.contains(boond(kind, i))]

    return run(found())


def test_an_empty_scope_restricts_nothing_and_reads_nothing(boond_api: FakeBoond) -> None:
    assert inside(boond_api, Scope()) == [1, 2, 3, 4]
    assert boond_api.calls == []


@pytest.mark.parametrize(
    ("scope", "expected"),
    [
        (Scope(managers=(10,)), [1, 2]),
        (Scope(managers=(10, 11)), [1, 2, 3]),
        (Scope(agencies=(1,)), [1, 3]),
        (Scope(flag="Pilote"), [1, 3]),
        (Scope(managers=(10,), agencies=(1,)), [1]),
        (Scope(managers=(11,), flag="Pilote"), [3]),
    ],
)
def test_every_criterion_given_must_hold(
    boond_api: FakeBoond, scope: Scope, expected: list[int]
) -> None:
    assert inside(boond_api, scope) == expected


@pytest.mark.parametrize("scope", [Scope(managers=(999,)), Scope(agencies=(999,))])
def test_an_unknown_id_is_an_error_since_boond_ignores_the_filter(
    boond_api: FakeBoond, scope: Scope
) -> None:
    with pytest.raises(BoondReadError, match="filtre de périmètre ignoré"):
        inside(boond_api, scope)
    assert len(boond_api.calls) == 1


def test_a_manager_without_any_record_gives_an_empty_scope(boond_api: FakeBoond) -> None:
    assert inside(boond_api, Scope(managers=(11,), agencies=(2,))) == []


def test_an_unknown_flag_stops_the_run(boond_api: FakeBoond) -> None:
    with pytest.raises(BoondReadError, match="« Absent » absent de Boond"):
        inside(boond_api, Scope(flag="Absent"))


def test_a_company_is_judged_on_its_own_manager(boond_api: FakeBoond) -> None:
    assert inside(boond_api, Scope(managers=(10,)), "company") == [50]


@pytest.mark.parametrize(
    "ref", [partner_central("lead", "eng-1"), boond("contact", 7), boond("resource", 11)]
)
def test_what_has_no_scope_is_always_inside(boond_api: FakeBoond, ref: Ref) -> None:
    assert run(Perimeter(boond_api, Scope(managers=(10,))).contains(ref))
    assert boond_api.calls == []


def test_the_scope_is_read_once_on_every_page(
    boond_api: FakeBoond, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "PAGE_SIZE", 1)
    assert inside(boond_api, Scope(managers=(10, 11))) == [1, 2, 3]
    assert [arguments["page"] for _, arguments in boond_api.calls] == [1, 2, 3]


def test_a_scope_too_wide_to_be_read_is_an_error(
    boond_api: FakeBoond, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "PAGE_SIZE", 1)
    monkeypatch.setattr(module, "MAX_PAGES", 2)
    with pytest.raises(BoondReadError, match="trop large"):
        inside(boond_api, Scope(managers=(10, 11)))
