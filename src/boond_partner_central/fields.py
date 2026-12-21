"""Champs d'une écriture Partner Central, à plat, pour les montrer au commercial."""

from collections.abc import Iterator
from typing import Any


def dotted_fields(value: Any, path: str = "") -> Iterator[tuple[str, str]]:
    """Chaque valeur feuille avec son chemin : ``Customer.Account.CompanyName``, ``Tags[1]``."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield from dotted_fields(item, f"{path}.{key}" if path else str(key))
    elif isinstance(value, list):
        for index, item in enumerate(value, start=1):
            yield from dotted_fields(item, f"{path}[{index}]")
    else:
        yield path, str(value)


def field_lines(value: Any) -> list[str]:
    """Une ligne « - chemin : valeur » par champ."""
    return [f"- {path} : {item}" for path, item in dotted_fields(value)]


def differences(expected: Any, actual: Any) -> list[str]:
    """Écarts entre le brouillon validé et l'écriture préparée, une ligne par champ."""
    wanted = dict(dotted_fields(expected))
    written = dict(dotted_fields(actual))
    lines = [
        f"- retiré : {path} ({value})" for path, value in wanted.items() if path not in written
    ]
    lines += [
        f"- modifié : {path} : {value} → {written[path]}"
        for path, value in wanted.items()
        if path in written and written[path] != value
    ]
    lines += [
        f"- ajouté : {path} : {value}" for path, value in written.items() if path not in wanted
    ]
    return lines


def unwrap_payload(parameters: Any) -> Any:
    """Champs d'une écriture, sans l'enveloppe ``payload`` (inutile de la répéter)."""
    if isinstance(parameters, dict) and set(parameters) == {"payload"}:
        inner = parameters["payload"]
        if isinstance(inner, dict):
            return inner
    return parameters


def draft_gaps(expected: Any, actual: Any) -> list[str]:
    """Écarts entre le brouillon validé (validation n° 1) et l'écriture préparée, titrés."""
    gaps = differences(expected, actual)
    if not gaps:
        return ["Aucun écart avec le brouillon validé (validation n° 1).", ""]
    return ["Écarts avec le brouillon validé (validation n° 1) :", *gaps, ""]
