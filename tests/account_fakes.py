"""Fake Partner Central customer accounts, in the ``SearchCustomerAccounts`` format.

Dates are already in ISO 8601, as ``PartnerCentralReader`` returns them. Companies and
domains are fictitious.
"""

from typing import Any

MODIFIED = "2026-12-02T10:00:00+00:00"
ARN_PREFIX = "arn:aws:partnercentral:us-east-1:111111111111:catalog/Sandbox/customer-account/"


def enrichment(
    *,
    planning: str = "NOT_QUALIFIED",
    programs: tuple[str, ...] = (),
    solution: str = "MEDIUM",
    marketplace: str | None = None,
    segment: str = "SMB",
    get_format: bool = False,
) -> dict[str, Any]:
    """``AwsEnrichment`` of an account; ``get_format`` names the qualification as Get does."""
    key = "CustomerAccountPlanningQualification" if get_format else "AccountPlanningQualification"
    customer: dict[str, Any] = {
        key: planning,
        "Industry": "Manufacturing",
        "Segment": segment,
        "Geo": "EMEA",
        "Country": "France",
    }
    if programs:
        customer["EligiblePrograms"] = list(programs)
    insights: dict[str, Any] = {"SolutionScore": solution, "SolutionCategory": "Data & Analytics"}
    if marketplace:
        insights["MarketplaceEngagementScore"] = marketplace
    return {"Customer": customer, "Insights": insights}


def customer_account(
    ident: str = "cust-acc-1",
    *,
    partner_id: str = "BOOND-CSOC7540",
    company: str = "Altiplano Énergie",
    status: str = "ENRICHED",
    modified: str = MODIFIED,
    website: str | None = None,
    aws: dict[str, Any] | None = None,
    existing: str | None = None,
) -> dict[str, Any]:
    account: dict[str, Any] = {"CompanyName": company, "Address": {"CountryCode": "FR"}}
    if website:
        account["WebsiteUrl"] = website
    summary: dict[str, Any] = {
        "Arn": f"{ARN_PREFIX}{ident}",
        "Id": ident,
        "Catalog": "Sandbox",
        "EnrichmentStatus": status,
        "PartnerAccountIdentifier": partner_id,
        "CreatedDate": MODIFIED,
        "LastModifiedDate": modified,
        "CustomerAccount": account,
    }
    if status == "ENRICHED":
        summary["AwsEnrichment"] = enrichment() if aws is None else aws
    if existing:
        summary["ExistingCustomerAccountArn"] = f"{ARN_PREFIX}{existing}"
    return summary
