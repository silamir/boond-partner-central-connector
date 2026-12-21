"""Lectures Partner Central de l'agent, sans écriture.

Chaque méthode est déterministe et renvoie du JSON simple (dates en ISO 8601,
sans métadonnées HTTP), prêt à être exposé comme outil de l'agent. Le catalog
est celui du stage (``Sandbox`` en ``demo``, ``AWS`` en ``pilot``) : un outil
ne peut pas en changer.

Les listes suivent la pagination jusqu'au bout, ou jusqu'à ``limit``
éléments. Les quotas de lecture (10 appels par seconde) sont tenus par le
mode de reprise ``adaptive`` de botocore, qui ralentit les appels quand AWS
répond par une limitation de débit.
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


def plain(value: Any) -> Any:
    """Copie JSON-compatible d'une réponse boto3 : dates en ISO 8601."""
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
        """Catalog lu : ``Sandbox`` ou ``AWS``."""
        return self._catalog

    @classmethod
    def for_stage(
        cls, config: PartnerCentralAccess, base: boto3.Session | None = None
    ) -> "PartnerCentralReader":
        """Lecteur de ``config``, avec le rôle Partner Central (voir ``partner_central``)."""
        session = partner_central_session(config, base)
        return cls(
            session.client("partnercentral-selling", region_name=config.region, config=RETRIES),
            session.client("partnercentral-benefits", region_name=config.region, config=RETRIES),
            config.catalog,
        )

    def list_opportunities(
        self, life_cycle_stages: list[str] | None = None, limit: int | None = None
    ) -> list[dict[str, Any]]:
        """Opportunités ACE du catalog, des plus récemment modifiées aux plus anciennes.

        ``life_cycle_stages`` filtre sur l'étape (``Prospect``, ``Qualified``,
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
        """Détail d'une opportunité ACE (client, projet, étape, équipe)."""
        response = self._selling.get_opportunity(Catalog=self._catalog, Identifier=identifier)
        return plain(response)  # type: ignore[no-any-return]

    def get_aws_opportunity_summary(self, identifier: str) -> dict[str, Any]:
        """Vue AWS d'une opportunité : implication, motion de co-vente, insights."""
        response = self._selling.get_aws_opportunity_summary(
            Catalog=self._catalog, RelatedOpportunityIdentifier=identifier
        )
        return plain(response)  # type: ignore[no-any-return]

    def list_leads(self, limit: int | None = None) -> list[dict[str, Any]]:
        """Leads : engagements portant un contexte ``Lead``, sans leur contenu."""
        pages = self._selling.get_paginator("list_engagements").paginate(
            Catalog=self._catalog,
            ContextTypes=[LEAD_CONTEXT],
            PaginationConfig=_pagination(limit),
        )
        return _collect(pages, "EngagementSummaryList")

    def list_lead_invitations(self, limit: int | None = None) -> list[dict[str, Any]]:
        """Leads envoyés par AWS et pas encore acceptés (invitations ``LeadInvitation``)."""
        pages = self._selling.get_paginator("list_engagement_invitations").paginate(
            Catalog=self._catalog,
            ParticipantType="RECEIVER",
            PayloadType=["LeadInvitation"],
            Status=["PENDING"],
            PaginationConfig=_pagination(limit),
        )
        return _collect(pages, "EngagementInvitationSummaries")

    def get_lead(self, identifier: str) -> dict[str, Any]:
        """Lead complet : contexte ``Lead`` et enrichissement AWS ``ProspectingResult``."""
        response = self._selling.get_engagement(Catalog=self._catalog, Identifier=identifier)
        return plain(response)  # type: ignore[no-any-return]

    def list_benefit_applications(self, limit: int | None = None) -> list[dict[str, Any]]:
        """Demandes de financement et d'avantages AWS (programmes, statut, étape)."""
        pages = self._benefits.get_paginator("list_benefit_applications").paginate(
            Catalog=self._catalog, PaginationConfig=_pagination(limit)
        )
        return _collect(pages, "BenefitApplicationSummaries")

    def list_benefits(self, limit: int | None = None) -> list[dict[str, Any]]:
        """Avantages AWS ouverts au partenaire (programmes et modes d'attribution)."""
        pages = self._benefits.get_paginator("list_benefits").paginate(
            Catalog=self._catalog, PaginationConfig=_pagination(limit)
        )
        return _collect(pages, "BenefitSummaries")
