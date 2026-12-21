"""Access to the Partner Central APIs from the agent's account.

The Partner Central APIs only answer calls from the AWS account linked to Partner
Central. An agent that runs in another account assumes a role there; the credentials
it gets are refreshed automatically before they expire, because an AgentCore agent
lives longer than an STS session. An agent that runs in the linked account itself has
no role to assume.
"""

from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

import boto3
import botocore.session
from botocore.credentials import (
    AssumeRoleCredentialFetcher,
    CredentialProvider,
    CredentialResolver,
    DeferredRefreshableCredentials,
)

if TYPE_CHECKING:
    from types_boto3_partnercentral_selling import PartnerCentralSellingAPIClient

SESSION_NAME = "boond-partner-central"


class Catalog(StrEnum):
    """Partner Central catalog targeted by the agent's calls."""

    SANDBOX = "Sandbox"
    AWS = "AWS"


class PartnerCentralAccess(Protocol):
    """Where to reach Partner Central: region, catalog and role to assume in the linked account.

    Without a role (``partner_central_role_arn`` set to ``None``), the agent calls Partner
    Central with its own credentials: it then runs in the linked account.
    """

    @property
    def region(self) -> str: ...

    @property
    def catalog(self) -> Catalog: ...

    @property
    def partner_central_role_arn(self) -> str | None: ...

    @property
    def partner_central_external_id(self) -> str | None: ...


class _AssumedRoleProvider(CredentialProvider):
    """Provides botocore with credentials that are already built (and refreshable)."""

    METHOD = "boond-partner-central-assume-role"

    def __init__(self, credentials: DeferredRefreshableCredentials) -> None:
        super().__init__()
        self._credentials = credentials

    def load(self) -> DeferredRefreshableCredentials:
        return self._credentials


def partner_central_session(
    config: PartnerCentralAccess, base: boto3.Session | None = None
) -> boto3.Session:
    """boto3 session that acts with the Partner Central role of ``config``.

    ``base`` provides the source credentials: those of the agent's execution role on
    AgentCore, or the developer's own in a local deployment. Without a role to assume,
    ``base`` is returned as is.
    """
    base = base or boto3.Session(region_name=config.region)
    if config.partner_central_role_arn is None:
        return base
    source = base.get_credentials()
    if source is None:
        raise RuntimeError("aucun identifiant AWS source pour assumer le rôle Partner Central")
    fetcher = AssumeRoleCredentialFetcher(
        client_creator=base.client,
        source_credentials=source,
        role_arn=config.partner_central_role_arn,
        extra_args=_assume_role_args(config),
    )
    credentials = DeferredRefreshableCredentials(
        refresh_using=fetcher.fetch_credentials, method="assume-role"
    )
    core = botocore.session.Session()
    core.register_component(
        "credential_provider", CredentialResolver([_AssumedRoleProvider(credentials)])
    )
    return boto3.Session(botocore_session=core, region_name=config.region)


def _assume_role_args(config: PartnerCentralAccess) -> dict[str, str]:
    args = {"RoleSessionName": SESSION_NAME}
    if config.partner_central_external_id is not None:
        args["ExternalId"] = config.partner_central_external_id
    return args


def selling_client(
    config: PartnerCentralAccess, base: boto3.Session | None = None
) -> "PartnerCentralSellingAPIClient":
    """``partnercentral-selling`` client, through the Partner Central role of ``config``."""
    return partner_central_session(config, base).client(
        "partnercentral-selling", region_name=config.region
    )
