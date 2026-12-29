"""Markdown report of the account map."""

import json
from dataclasses import replace
from datetime import date
from typing import TYPE_CHECKING, Any

import boto3
from markdown_it import MarkdownIt
from moto import mock_aws

from boond_partner_central.account_issues import AccountIssue, IssueKind
from boond_partner_central.account_map import Account, AccountMap, EnrichmentUpdate, Status
from boond_partner_central.account_report import (
    CONTENT_TYPE,
    JSON_CONTENT_TYPE,
    cell,
    filename,
    publish,
    render,
)
from boond_partner_central.mappings import boond, partner_central

if TYPE_CHECKING:
    from types_boto3_s3 import S3Client

TODAY = date(2026, 12, 18)


def account(name: str, status: Status, action: str, **ids: tuple[str, ...]) -> Account:
    return Account(
        company=boond("company", 1),
        name=name,
        status=status,
        next_action=action,
        ace=ids.get("ace", ()),
        boond=ids.get("boond", ()),
        leads=ids.get("leads", ()),
        customer_accounts=ids.get("customer_accounts", ()),
    )


def sample(
    *,
    scope_flag: str | None = "DEMO",
    updates: tuple[EnrichmentUpdate, ...] = (),
    **unmapped: int,
) -> AccountMap:
    return AccountMap(
        accounts=(
            account(
                "Brisach | Santé", Status.ACTIVE_CO_SELL, "Suivre O1", ace=("O1",), boond=("2987",)
            ),
            account("Delta_Mobilités", Status.ACTIVE_CO_SELL, "Suivre O2", ace=("O2",)),
            account("Corvette <Retail>", Status.LEAD_TO_WORK, "Reprendre eng-1", leads=("eng-1",)),
            account(
                "Galaxie Logistique",
                Status.ACCOUNT_TO_ACTIVATE,
                "Ouvrir une piste de co-sell",
                customer_accounts=("cust-acc-6",),
            ),
        ),
        scope_flag=scope_flag,
        catalog="Sandbox",
        generated_on=TODAY,
        unmapped={"ace_opportunities": 1, "leads": 2, **unmapped},
        enrichment_updates=updates,
    )


def tables(markdown: str) -> list[list[list[str]]]:
    """Cells of each table, as a GitHub rendering would show them."""
    tokens = MarkdownIt("commonmark").enable("table").parse(markdown)
    found: list[list[list[str]]] = []
    row: list[str] | None = None
    for token in tokens:
        if token.type == "table_open":
            found.append([])
        elif token.type == "tr_open":
            row = []
        elif token.type == "inline" and row is not None:
            row.append(token.content)
        elif token.type == "tr_close" and row is not None:
            found[-1].append(row)
            row = None
    return found


def test_the_report_groups_accounts_by_status() -> None:
    markdown = render(sample())
    assert markdown.startswith("# Carte des comptes co-sell AWS\n\nAu 18/12/2026.")
    assert "sociétés qui portent le flag DEMO seulement" in markdown
    headings = [line for line in markdown.splitlines() if line.startswith("## ")]
    assert headings == [
        "## Co-sell actif (2)",
        "## Opportunité à déclarer (0)",
        "## Lead AWS à traiter (1)",
        "## Compte AWS à activer (1)",
        "## Pas de signal (0)",
        "## Changements de statut (7 derniers jours)",
        "## Évolutions de l'enrichissement AWS (7 derniers jours)",
        "## Signaux sans compte Boond",
    ]
    assert markdown.count("Aucun compte.") == 2
    assert "Aucune évolution." in markdown
    assert "- 1 opportunité ACE ouverte\n" in markdown
    assert "- 2 leads Partner Central\n" in markdown
    assert "- 0 compte client Partner Central\n" in markdown
    assert "- 0 opportunité Boond ouverte sans société\n" in markdown


def test_each_table_keeps_its_columns_whatever_the_names() -> None:
    summary, active, leads, cross = tables(render(sample()))
    assert summary[1:] == [
        ["Co-sell actif", "2"],
        ["Opportunité à déclarer", "0"],
        ["Lead AWS à traiter", "1"],
        ["Compte AWS à activer", "1"],
        ["Pas de signal", "0"],
    ]
    assert all(len(row) == 6 for row in active + leads + cross)
    assert active[1] == ["Brisach | Santé", "Suivre O1", "O1", "2987", "—", "—"]
    assert cross[1][-1] == "cust-acc-6"
    assert leads[1][0] == "Corvette \\<Retail\\>"
    html = MarkdownIt("commonmark").enable("table").render(render(sample()))
    assert "<td>Brisach | Santé</td>" in html
    assert "<td>Delta_Mobilités</td>" in html
    assert "&lt;Retail&gt;" in html and "<Retail>" not in html


def test_the_enrichment_changes_of_the_week_are_listed() -> None:
    update = EnrichmentUpdate(
        company=boond("company", 1),
        name="Brisach | Santé",
        subject="compte client cust-acc-1",
        on=date(2026, 12, 17),
        changes=("Score de solution : Medium → High", "Nouveau programme éligible : PGP"),
    )
    markdown = render(sample(updates=(update,), customer_accounts=3))
    assert (
        "- **Brisach \\| Santé**, compte client cust-acc-1, le 17/12 : "
        "Score de solution : Medium → High ; Nouveau programme éligible : PGP\n"
    ) in markdown
    assert "- 3 comptes clients Partner Central\n" in markdown


def test_cells_stay_on_one_line() -> None:
    assert cell("Ligne 1\n  ligne `2` *gras*") == "Ligne 1 ligne \\`2\\` \\*gras\\*"


def test_the_pilot_report_covers_every_account() -> None:
    markdown = render(sample(scope_flag=None, boond_opportunities_without_company=309))
    assert "sociétés avec un signal AWS ou une opportunité Boond ouverte" in markdown
    assert "- 309 opportunités Boond ouvertes sans société\n" in markdown


def test_the_attachment_is_named_after_the_day() -> None:
    assert filename(sample()) == "carte-des-comptes-2026-12-18.md"


def test_publish_writes_the_dated_report_and_the_latest() -> None:
    with mock_aws():
        s3: S3Client = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="reports")
        keys = publish(s3, "reports", sample(), "# Carte")
        assert keys == [
            "account-map/2026-12-18.md",
            "account-map/latest.md",
            "account-map/2026-12-18.json",
            "account-map/latest.json",
        ]
        for key in keys[2:]:
            found: Any = s3.get_object(Bucket="reports", Key=key)
            assert found["ContentType"] == JSON_CONTENT_TYPE
            assert json.loads(found["Body"].read()) == sample().as_dict()
        for key in keys[:2]:
            stored: Any = s3.get_object(Bucket="reports", Key=key)
            assert stored["ContentType"] == CONTENT_TYPE
            assert stored["Body"].read() == b"# Carte"


def test_the_accounts_to_check_are_listed_by_reason() -> None:
    issues = (
        AccountIssue(
            IssueKind.AWS_UNKNOWN,
            boond("company", 7540),
            "Altiplano | Énergie",
            "Compléter le site web dans Boond",
            partner_central("account", "cust-acc-1"),
        ),
        AccountIssue(IssueKind.SAME_COMPANY, boond("company", 7541), "Brisach", "Fusionner"),
        AccountIssue(
            IssueKind.AWS_DUPLICATE,
            None,
            "Fjord",
            "Fusionner dans Partner Central",
            partner_central("account", "cust-acc-2"),
        ),
    )
    markdown = render(replace(sample(), issues=issues))
    assert "## Comptes clients à vérifier (3)" in markdown
    assert "### Client inconnu d'AWS (1)" in markdown
    rows = [row for table in tables(markdown) for row in table]
    unknown = ["Altiplano | Énergie", "7540", "cust-acc-1", "Compléter le site web dans Boond"]
    assert unknown in rows
    assert ["Brisach", "7541", "—", "Fusionner"] in rows
    assert ["Fjord", "—", "cust-acc-2", "Fusionner dans Partner Central"] in rows
    assert "à vérifier" not in render(sample())
