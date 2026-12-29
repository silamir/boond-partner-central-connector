"""Customer accounts that a person has to look at, and what is expected.

They are listed in the account map report (``account_report``) until they are settled: a likely
duplicate held back before its creation, an account AWS does not recognize or already knows
under another one, values that differ, a company out of scope, a write that was refused.
"""

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from boond_partner_central.account_batches import AccountPayload
from boond_partner_central.customer_accounts import CustomerAccount, EnrichmentStatus
from boond_partner_central.mappings import Ref
from boond_partner_central.matching import CompanyFacts, normalize_name


class IssueKind(StrEnum):
    SAME_COMPANY = "same_company"
    AWS_DUPLICATE = "aws_duplicate"
    AWS_UNKNOWN = "aws_unknown"
    DIFFERENT = "different"
    OUT_OF_SCOPE = "out_of_scope"
    REFUSED = "refused"


ISSUE_LABELS: Final[Mapping[IssueKind, str]] = {
    IssueKind.SAME_COMPANY: "Doublon probable, compte non créé",
    IssueKind.AWS_DUPLICATE: "Doublon d'un autre compte client",
    IssueKind.AWS_UNKNOWN: "Client inconnu d'AWS",
    IssueKind.DIFFERENT: "Valeurs différentes entre Boond et AWS",
    IssueKind.OUT_OF_SCOPE: "Société hors du périmètre",
    IssueKind.REFUSED: "Écriture refusée par Partner Central",
}


@dataclass(frozen=True)
class AccountIssue:
    """A company or an account that a person has to look at."""

    kind: IssueKind
    company: Ref | None
    name: str
    action: str
    """What is expected, in French."""
    account: Ref | None = None


def held(name: str, account: CustomerAccount) -> bool:
    values = {
        "name": account.company,
        "website": account.website or account.domain,
        "country": account.country,
    }
    return bool(values[name])


def aws_issue(account: CustomerAccount, company: Ref | None) -> AccountIssue | None:
    """What AWS says about an account."""
    if account.status == EnrichmentStatus.ACTION_REQUIRED:
        other = f" avec {account.duplicate_of}" if account.duplicate_of else ""
        kind, action = IssueKind.AWS_DUPLICATE, f"Fusionner dans Partner Central{other}"
    elif account.status == EnrichmentStatus.NO_MATCH_FOUND:
        kind = IssueKind.AWS_UNKNOWN
        missing = [
            label
            for name, label in (("website", "le site web"), ("country", "le pays"))
            if not held(name, account)
        ]
        action = (
            f"Compléter {' et '.join(missing)} dans Boond"
            if missing
            else "Vérifier le nom et le site web dans Boond"
        )
    else:
        return None
    return AccountIssue(kind, company, account.company, action, account.ref)


def _keys(name: str, facts: CompanyFacts) -> list[str]:
    """What tells that two records are the same company: its name, its website domains."""
    normalized = normalize_name(name)
    named = [f"name {normalized}"] if normalized else []
    return [*named, *(f"domain {domain}" for domain in facts.domains)]


def _payload_keys(payload: AccountPayload) -> list[str]:
    return _keys(payload.name, CompanyFacts(payload.name, payload.website))


def split_duplicates(
    candidates: Sequence[AccountPayload], accounts: Iterable[CustomerAccount]
) -> tuple[list[AccountPayload], list[AccountIssue]]:
    """The companies to create, and those that look like another one, held back."""
    twins: dict[str, set[str]] = defaultdict(set)
    for account in accounts:
        for key in _keys(account.company, account.facts):
            twins[key].add(f"compte client {account.ref.id}")
    for payload in candidates:
        for key in _payload_keys(payload):
            twins[key].add(f"société Boond {payload.company.id}")
    kept, issues = [], []
    for payload in candidates:
        own = f"société Boond {payload.company.id}"
        others = sorted({t for key in _payload_keys(payload) for t in twins[key]} - {own})
        if not others:
            kept.append(payload)
            continue
        more = f" et {len(others) - 3} autres" if len(others) > 3 else ""
        action = (
            f"Même nom ou même site que {', '.join(others[:3])}{more} : fusionner les fiches, "
            "ou créer le compte dans Partner Central si ce sont deux clients"
        )
        issues.append(AccountIssue(IssueKind.SAME_COMPANY, payload.company, payload.name, action))
    return kept, issues
