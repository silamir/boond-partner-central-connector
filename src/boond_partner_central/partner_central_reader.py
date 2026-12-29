"""Partner Central reads of the agent, with no write.

Each method is deterministic and returns plain JSON (dates in ISO 8601, no HTTP
metadata), ready to be exposed as an agent tool. The catalog is the one set for the
deployment (``Sandbox`` or ``AWS``): a tool cannot change it.

Lists follow pagination to the end, or up to ``limit`` items. The read quotas (10 calls
per second) are kept by botocore's ``adaptive`` retry mode, which slows calls down when
AWS answers with throttling.
"""

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

import boto3
from botocore.config import Config

from boond_partner_central.partner_central import (
    Catalog,
    PartnerCentralAccess,
    partner_central_session,
)

if TYPE_CHECKING:
    from types_boto3_partnercentral_benefits import PartnerCentralBenefitsClient
    from types_boto3_partnercentral_selling import PartnerCentralSellingAPIClient
    from types_boto3_partnercentral_selling.type_defs import PaginatorConfigTypeDef

RETRIES = Config(retries={"mode": "adaptive", "total_max_attempts": 10})

LEAD_CONTEXT: Final = "Lead"

ACCOUNT_PAGE_SIZE: Final = 100
"""Customer accounts per page, the most ``SearchCustomerAccounts`` returns (20 by default):
each run reads every account, so larger pages mean five times fewer calls."""


def plain(value: Any) -> Any:
    """JSON-compatible copy of a boto3 response: dates in ISO 8601."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {k: plain(v) for k, v in value.items() if k != "ResponseMetadata"}
    if isinstance(value, list | tuple):
        return [plain(v) for v in value]
    return value


def _collect(pages: Iterable[Mapping[str, Any]], key: str) -> list[dict[str, Any]]:
    return [plain(item) for page in pages for item in page.get(key, [])]


def _pagination(limit: int | None) -> "PaginatorConfigTypeDef":
    if limit is not None and limit < 1:
        raise ValueError(f"limit doit être positif : {limit}")
    return {"MaxItems": limit} if limit else {}


class PartnerCentralReader:
    def __init__(
        self,
        selling: "PartnerCentralSellingAPIClient",
        benefits: "PartnerCentralBenefitsClient",
        catalog: Catalog,
    ) -> None:
        self._selling = selling
        self._benefits = benefits
        self._catalog = catalog.value

    @property
    def catalog(self) -> str:
        """Catalog read: ``Sandbox`` or ``AWS``."""
        return self._catalog

    @classmethod
    def for_stage(
        cls, config: PartnerCentralAccess, base: boto3.Session | None = None
    ) -> "PartnerCentralReader":
        """Reader for ``config``, with the Partner Central role (see ``partner_central``)."""
        session = partner_central_session(config, base)
        return cls(
            session.client("partnercentral-selling", region_name=config.region, config=RETRIES),
            session.client("partnercentral-benefits", region_name=config.region, config=RETRIES),
            config.catalog,
        )

    def list_opportunities(
        self, life_cycle_stages: list[str] | None = None, limit: int | None = None
    ) -> list[dict[str, Any]]:
        """ACE opportunities of the catalog, from the most recently modified to the oldest.

        ``life_cycle_stages`` filters on the stage (``Prospect``, ``Qualified``,
        ``Technical Validation``, ``Business Validation``, ``Committed``,
        ``Launched``, ``Closed Lost``).
        """
        kwargs: dict[str, Any] = {
            "Catalog": self._catalog,
            "Sort": {"SortBy": "LastModifiedDate", "SortOrder": "DESCENDING"},
            "PaginationConfig": _pagination(limit),
        }
        if life_cycle_stages:
            kwargs["LifeCycleStage"] = life_cycle_stages
        pages = self._selling.get_paginator("list_opportunities").paginate(**kwargs)
        return _collect(pages, "OpportunitySummaries")

    def get_opportunity(self, identifier: str) -> dict[str, Any]:
        """Details of an ACE opportunity (customer, project, stage, team)."""
        response = self._selling.get_opportunity(Catalog=self._catalog, Identifier=identifier)
        return plain(response)  # type: ignore[no-any-return]

    def get_aws_opportunity_summary(self, identifier: str) -> dict[str, Any]:
        """AWS view of an opportunity: involvement, co-selling motion, insights."""
        response = self._selling.get_aws_opportunity_summary(
            Catalog=self._catalog, RelatedOpportunityIdentifier=identifier
        )
        return plain(response)  # type: ignore[no-any-return]

    def list_leads(self, limit: int | None = None) -> list[dict[str, Any]]:
        """Leads: engagements that carry a ``Lead`` context, without their content."""
        pages = self._selling.get_paginator("list_engagements").paginate(
            Catalog=self._catalog,
            ContextTypes=[LEAD_CONTEXT],
            PaginationConfig=_pagination(limit),
        )
        return _collect(pages, "EngagementSummaryList")

    def list_lead_invitations(self, limit: int | None = None) -> list[dict[str, Any]]:
        """Leads sent by AWS and not accepted yet (``LeadInvitation`` invitations)."""
        pages = self._selling.get_paginator("list_engagement_invitations").paginate(
            Catalog=self._catalog,
            ParticipantType="RECEIVER",
            PayloadType=["LeadInvitation"],
            Status=["PENDING"],
            PaginationConfig=_pagination(limit),
        )
        return _collect(pages, "EngagementInvitationSummaries")

    def list_pending_invitations(self, limit: int | None = None) -> list[dict[str, Any]]:
        """Engagement invitations received (opportunity, lead, account plan) and unanswered."""
        pages = self._selling.get_paginator("list_engagement_invitations").paginate(
            Catalog=self._catalog,
            ParticipantType="RECEIVER",
            Status=["PENDING"],
            PaginationConfig=_pagination(limit),
        )
        return _collect(pages, "EngagementInvitationSummaries")

    def get_invitation(self, identifier: str) -> dict[str, Any]:
        """An engagement invitation: its customer and project, before it is accepted."""
        response = self._selling.get_engagement_invitation(
            Catalog=self._catalog, Identifier=identifier
        )
        return plain(response)  # type: ignore[no-any-return]

    def get_lead(self, identifier: str) -> dict[str, Any]:
        """Full lead: ``Lead`` context and AWS ``ProspectingResult`` enrichment."""
        response = self._selling.get_engagement(Catalog=self._catalog, Identifier=identifier)
        return plain(response)  # type: ignore[no-any-return]

    def get_prospecting_status(self, task: str, lead: str) -> tuple[str, str]:
        """Status of an enrichment asked for ``lead`` in ``task``, and why it failed."""
        response = self._selling.get_prospecting_from_engagement_task(
            Catalog=self._catalog, TaskIdentifier=task
        )
        for item in response["Engagements"]:
            if item["EngagementIdentifier"] == lead:
                return item["Status"], item.get("Message") or item.get("ReasonCode") or ""
        return "PENDING", ""

    def list_customer_accounts(
        self, modified_since: str | None = None, limit: int | None = None
    ) -> list[dict[str, Any]]:
        """Customer accounts (account mapping), with their AWS enrichment.

        ``modified_since`` (ISO 8601) keeps the accounts modified at or after that date, so
        that a run reads only what changed since the previous one.
        """
        kwargs: dict[str, Any] = {
            "Catalog": self._catalog,
            "Sort": {"SortBy": "LAST_MODIFIED_DATE", "SortOrder": "ASCENDING"},
            "PaginationConfig": {**_pagination(limit), "PageSize": ACCOUNT_PAGE_SIZE},
        }
        if modified_since:
            since = datetime.fromisoformat(modified_since)
            kwargs["Filter"] = {
                "GreaterThanOrEquals": {"Key": "LAST_MODIFIED_DATE", "Value": {"DateValue": since}}
            }
        pages = self._selling.get_paginator("search_customer_accounts").paginate(**kwargs)
        return _collect(pages, "CustomerAccountSummaries")

    def get_customer_account(self, identifier: str) -> dict[str, Any]:
        """A customer account: what the partner sent, its status and its AWS enrichment."""
        response = self._selling.get_customer_account(Catalog=self._catalog, Identifier=identifier)
        return plain(response)  # type: ignore[no-any-return]

    def list_benefit_applications(self, limit: int | None = None) -> list[dict[str, Any]]:
        """AWS funding and benefit applications (programs, status, stage)."""
        pages = self._benefits.get_paginator("list_benefit_applications").paginate(
            Catalog=self._catalog, PaginationConfig=_pagination(limit)
        )
        return _collect(pages, "BenefitApplicationSummaries")

    def list_benefits(self, limit: int | None = None) -> list[dict[str, Any]]:
        """AWS benefits open to the partner (programs and fulfillment types)."""
        pages = self._benefits.get_paginator("list_benefits").paginate(
            Catalog=self._catalog, PaginationConfig=_pagination(limit)
        )
        return _collect(pages, "BenefitSummaries")
