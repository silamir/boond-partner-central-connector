"""Markdown report of the account map.

The report groups the accounts by status, with the next action of each one,
then lists the status changes and the changes of the AWS enrichment noted in
Boond over the last days.
It renders as is on GitHub and in Claude Desktop (extended CommonMark tables),
is attached to the Monday digest, and is put in the deployment's reports
bucket, under ``account-map/<date>.md`` and ``account-map/latest.md``. The same
map in JSON (``AccountMap.as_dict``) goes next to it, for whoever filters it by
status or by manager without computing it again.

Texts taken from Boond or Partner Central (names, titles) are escaped: a
``|`` does not break a table, a ``<`` does not open a tag.
"""

import json
import re
from collections.abc import Iterable
from typing import TYPE_CHECKING, Final

from boond_partner_central.account_issues import ISSUE_LABELS, IssueKind
from boond_partner_central.account_map import (
    CHANGES_DAYS,
    STATUS_LABELS,
    Account,
    AccountMap,
    EnrichmentUpdate,
    Status,
    StatusChange,
)

if TYPE_CHECKING:
    from types_boto3_s3 import S3Client

PREFIX: Final = "account-map/"
LATEST: Final = f"{PREFIX}latest.md"
LATEST_JSON: Final = f"{PREFIX}latest.json"
CONTENT_TYPE: Final = "text/markdown; charset=utf-8"
JSON_CONTENT_TYPE: Final = "application/json; charset=utf-8"

_SPECIAL: Final = re.compile(r"([\\`*_\[\]<>|])")


def cell(value: str) -> str:
    """Text on one line, with no active Markdown character."""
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
        _ids(account.customer_accounts),
    ]
    return f"| {' | '.join(cells)} |"


def _section(status: Status, accounts: list[Account]) -> list[str]:
    lines = [f"## {STATUS_LABELS[status]} ({len(accounts)})", ""]
    if not accounts:
        return [*lines, "Aucun compte.", ""]
    header = (
        "| Compte | Prochaine action | Opportunités ACE | Opportunités Boond | Leads "
        "| Comptes clients AWS |"
    )
    return [*lines, header, "|---|---|---|---|---|---|", *map(_row, accounts), ""]


def _update(update: EnrichmentUpdate) -> str:
    changes = " ; ".join(cell(change) for change in update.changes)
    return f"- **{cell(update.name)}**, {cell(update.subject)}, le {update.on:%d/%m} : {changes}"


def _updates(account_map: AccountMap) -> list[str]:
    updates = account_map.enrichment_updates
    lines = [f"## Évolutions de l'enrichissement AWS ({CHANGES_DAYS} derniers jours)", ""]
    if not updates:
        return [*lines, "Aucune évolution.", ""]
    return [*lines, *map(_update, updates), ""]


def _change(change: StatusChange) -> str:
    return f"- **{cell(change.name)}**, le {change.on:%d/%m} : {change.before} → {change.after}"


def _changes(account_map: AccountMap) -> list[str]:
    lines = [f"## Changements de statut ({CHANGES_DAYS} derniers jours)", ""]
    if not account_map.status_changes:
        return [*lines, "Aucun changement.", ""]
    return [*lines, *map(_change, account_map.status_changes), ""]


def _issues(account_map: AccountMap) -> list[str]:
    """Customer accounts to check, with what is expected; no section when there is none."""
    if not account_map.issues:
        return []
    lines = [f"## Comptes clients à vérifier ({len(account_map.issues)})", ""]
    for kind in IssueKind:
        found = [issue for issue in account_map.issues if issue.kind is kind]
        if not found:
            continue
        lines += [
            f"### {ISSUE_LABELS[kind]} ({len(found)})",
            "",
            "| Société | Boond | Compte client | À faire |",
            "|---|---|---|---|",
        ]
        for issue in sorted(found, key=lambda issue: issue.name.lower()):
            company = issue.company.id if issue.company else "—"
            account = cell(issue.account.id) if issue.account else "—"
            lines.append(f"| {cell(issue.name)} | {company} | {account} | {cell(issue.action)} |")
        lines.append("")
    return lines


def _scope(account_map: AccountMap) -> str:
    if account_map.scope_flag:
        return f"sociétés qui portent le flag {account_map.scope_flag} seulement"
    return "sociétés avec un signal AWS ou une opportunité Boond ouverte"


def _plural(count: int, singular: str, plural: str) -> str:
    return f"{count} {singular if count <= 1 else plural}"


def render(account_map: AccountMap) -> str:
    """Markdown report of ``account_map``."""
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
    lines += _changes(account_map)
    lines += _updates(account_map)
    lines += _issues(account_map)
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
            unmapped.get("customer_accounts", 0),
            "compte client Partner Central",
            "comptes clients Partner Central",
        ),
        "- "
        + _plural(
            unmapped.get("boond_opportunities_without_company", 0),
            "opportunité Boond ouverte sans société",
            "opportunités Boond ouvertes sans société",
        ),
        "",
        "Statuts et prochaines actions calculés par des règles fixes, sans Claude. "
        "La carte n'écrit rien, ni dans Boond ni dans Partner Central.",
        "",
    ]
    return "\n".join(lines)


def filename(account_map: AccountMap) -> str:
    """Name of the attachment: ``carte-des-comptes-<date>.md``."""
    return f"carte-des-comptes-{account_map.generated_on.isoformat()}.md"


def publish(client: "S3Client", bucket: str, account_map: AccountMap, markdown: str) -> list[str]:
    """Upload the dated report and ``latest.md``, then both in JSON; return their keys."""
    dated = f"{PREFIX}{account_map.generated_on.isoformat()}"
    data = json.dumps(account_map.as_dict(), ensure_ascii=False)
    files = {
        f"{dated}.md": (markdown, CONTENT_TYPE),
        LATEST: (markdown, CONTENT_TYPE),
        f"{dated}.json": (data, JSON_CONTENT_TYPE),
        LATEST_JSON: (data, JSON_CONTENT_TYPE),
    }
    for key, (body, content_type) in files.items():
        client.put_object(Bucket=bucket, Key=key, Body=body.encode(), ContentType=content_type)
    return list(files)
