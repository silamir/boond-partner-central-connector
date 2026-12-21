"""Rapport Markdown de la carte des comptes (MAP-02).

Le rapport regroupe les comptes par statut, avec la prochaine action de
chacun. Il s'affiche tel quel sur GitHub et dans Claude Desktop (tableaux
CommonMark étendus), part en pièce jointe de la synthèse du lundi et est
déposé dans le bucket des rapports du stage, sous ``account-map/<date>.md`` et
``account-map/latest.md``.

Les textes repris de Boond ou de Partner Central (noms, titres) sont
échappés : un ``|`` ne casse pas un tableau, un ``<`` n'ouvre pas de balise.
"""

import re
from collections.abc import Iterable
from typing import TYPE_CHECKING, Final

from boond_partner_central.account_map import STATUS_LABELS, Account, AccountMap, Status

if TYPE_CHECKING:
    from types_boto3_s3 import S3Client

PREFIX: Final = "account-map/"
LATEST: Final = f"{PREFIX}latest.md"
CONTENT_TYPE: Final = "text/markdown; charset=utf-8"

_SPECIAL: Final = re.compile(r"([\\`*_\[\]<>|])")


def cell(value: str) -> str:
    """Texte sur une ligne, sans caractère Markdown actif."""
    return _SPECIAL.sub(r"\\\1", " ".join(value.split()))


def _ids(values: Iterable[str]) -> str:
    return ", ".join(cell(value) for value in values) or "—"


def _row(account: Account) -> str:
    cells = [
        cell(account.name),
        cell(account.next_action),
        _ids(account.ace),
        _ids(account.boond),
        _ids(account.leads),
    ]
    return f"| {' | '.join(cells)} |"


def _section(status: Status, accounts: list[Account]) -> list[str]:
    lines = [f"## {STATUS_LABELS[status]} ({len(accounts)})", ""]
    if not accounts:
        return [*lines, "Aucun compte.", ""]
    header = "| Compte | Prochaine action | Opportunités ACE | Opportunités Boond | Leads |"
    return [*lines, header, "|---|---|---|---|---|", *map(_row, accounts), ""]


def _scope(account_map: AccountMap) -> str:
    if account_map.scope_flag:
        return f"sociétés qui portent le flag {account_map.scope_flag} seulement"
    return "sociétés avec un signal AWS ou une opportunité Boond ouverte"


def _plural(count: int, singular: str, plural: str) -> str:
    return f"{count} {singular if count <= 1 else plural}"


def render(account_map: AccountMap) -> str:
    """Rapport Markdown de ``account_map``."""
    unmapped = account_map.unmapped
    lines = [
        "# Carte des comptes co-sell AWS",
        "",
        f"Au {account_map.generated_on:%d/%m/%Y}. Périmètre : {_scope(account_map)}. "
        f"Catalog ACE : {cell(account_map.catalog)}.",
        "",
        "| Statut | Comptes |",
        "|---|---:|",
        *(f"| {STATUS_LABELS[s]} | {len(account_map.of(s))} |" for s in Status),
        "",
    ]
    for status in Status:
        lines += _section(status, account_map.of(status))
    lines += [
        "## Signaux sans compte Boond",
        "",
        "- "
        + _plural(
            unmapped.get("ace_opportunities", 0),
            "opportunité ACE ouverte",
            "opportunités ACE ouvertes",
        ),
        "- " + _plural(unmapped.get("leads", 0), "lead Partner Central", "leads Partner Central"),
        "- "
        + _plural(
            unmapped.get("boond_opportunities_without_company", 0),
            "opportunité Boond ouverte sans société",
            "opportunités Boond ouvertes sans société",
        ),
        "",
        "Statuts et prochaines actions calculés par des règles fixes, sans Claude. "
        "Rien n'a été écrit dans Boond ni dans Partner Central.",
        "",
    ]
    return "\n".join(lines)


def filename(account_map: AccountMap) -> str:
    """Nom de la pièce jointe : ``carte-des-comptes-<date>.md``."""
    return f"carte-des-comptes-{account_map.generated_on.isoformat()}.md"


def publish(client: "S3Client", bucket: str, account_map: AccountMap, markdown: str) -> list[str]:
    """Dépose le rapport daté et ``latest.md`` ; renvoie leurs clés."""
    keys = [f"{PREFIX}{account_map.generated_on.isoformat()}.md", LATEST]
    for key in keys:
        client.put_object(Bucket=bucket, Key=key, Body=markdown.encode(), ContentType=CONTENT_TYPE)
    return keys
