"""Fake Partner Central leads, in the ``GetEngagement`` format (dates already in ISO).

Companies, people and domains are fictitious.
"""

from typing import Any

from botocore.exceptions import ClientError

MODIFIED = "2026-12-17T09:30:00+00:00"


def engagement(
    ident: str = "eng-1",
    *,
    modified: str = MODIFIED,
    company: str = "Fictive Industrie SAS",
    website: str = "https://www.fictive-industrie.example",
    contact: dict[str, str] | None = None,
    prospecting: dict[str, Any] | None = None,
    insights: dict[str, Any] | None = None,
    country: str = "FR",
) -> dict[str, Any]:
    person = (
        {
            "FirstName": "Jeanne",
            "LastName": "Fictive",
            "Email": "Jeanne.Fictive@fictive-industrie.example",
            "BusinessTitle": "DSI",
        }
        if contact is None
        else contact
    )
    lead: dict[str, Any] = {
        "QualificationStatus": "Qualified",
        "Customer": {
            "CompanyName": company,
            "WebsiteUrl": website,
            "Industry": "Manufacturing",
            "Address": {"City": "Lyon", "PostalCode": "69001", "CountryCode": country},
            "MarketSegment": "Medium",
            "AwsMaturity": "Early",
        },
        "Interactions": [
            {
                "SourceType": "Partner",
                "SourceName": "Salon Cloud",
                "Usecase": "Migration",
                "InteractionDate": "2026-12-01T10:00:00+00:00",
                "BusinessProblem": "Ancienne demande",
                "Contact": {"FirstName": "Paul", "LastName": "Ancien"},
            },
            {
                "SourceType": "Partner",
                "SourceName": "Webinaire",
                "Usecase": "Data Lake",
                "InteractionDate": "2026-12-15T10:00:00+00:00",
                "BusinessProblem": "Les rapports arrivent avec deux jours de retard.",
                "Contact": person,
            },
        ],
    }
    if insights is not None:
        lead["Insights"] = insights
    contexts: list[dict[str, Any]] = [{"Id": "c1", "Type": "Lead", "Payload": {"Lead": lead}}]
    if prospecting is not None:
        contexts.append(
            {"Id": "c2", "Type": "ProspectingResult", "Payload": {"ProspectingResult": prospecting}}
        )
    return {
        "Id": ident,
        "Title": f"Lead {company}",
        "CreatedAt": "2026-12-01T08:00:00+00:00",
        "ModifiedAt": modified,
        "Contexts": contexts,
    }


def prospecting(**insights: Any) -> dict[str, Any]:
    return {
        "Aws": {
            "Customer": {
                "Segment": "Mid-Market",
                "CompanySize": "201-500",
                "SubIndustry": "Industrial Machinery",
                "EligiblePrograms": insights.pop("programs", []),
            },
            "Insights": insights,
        }
    }


class FakeLeadReader:
    """``PartnerCentralReader`` limited to leads."""

    def __init__(self, *leads: dict[str, Any], invitations: int = 0) -> None:
        self.leads = {lead["Id"]: lead for lead in leads}
        self.invitations = [{"Id": f"engi-{n}"} for n in range(invitations)]
        self.reads: list[str] = []

    def list_leads(self, limit: int | None = None) -> list[dict[str, Any]]:
        summaries = [
            {"Id": lead["Id"], "ModifiedAt": lead["ModifiedAt"], "ContextTypes": ["Lead"]}
            for lead in self.leads.values()
        ]
        return summaries[:limit] if limit else summaries

    def list_lead_invitations(self, limit: int | None = None) -> list[dict[str, Any]]:
        return self.invitations

    def list_pending_invitations(self, limit: int | None = None) -> list[dict[str, Any]]:
        return self.invitations

    def get_lead(self, identifier: str) -> dict[str, Any]:
        self.reads.append(identifier)
        if identifier not in self.leads:
            raise ClientError(
                {"Error": {"Code": "ResourceNotFoundException", "Message": "absent"}},
                "GetEngagement",
            )
        return self.leads[identifier]
