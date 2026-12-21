"""Accès aux API Partner Central depuis le compte de l'agent.

Les API Partner Central ne répondent que depuis le compte AWS lié à Partner
Central. Un agent qui tourne dans un autre compte y assume un rôle ; les
identifiants obtenus sont renouvelés automatiquement avant expiration, car un
agent AgentCore vit plus longtemps qu'une session STS. Un agent qui tourne
dans le compte lié lui-même n'a pas de rôle à assumer.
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
    """Catalog Partner Central visé par les appels de l'agent."""

    SANDBOX = "Sandbox"
    AWS = "AWS"


class PartnerCentralAccess(Protocol):
    """Où joindre Partner Central : région, catalog et rôle à assumer dans le compte lié.

    Sans rôle (``partner_central_role_arn`` à ``None``), l'agent appelle
    Partner Central avec ses propres identifiants : il tourne alors dans le
    compte lié.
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
    """Fournit à botocore des identifiants déjà construits (renouvelables)."""

    METHOD = "boond-partner-central-assume-role"

    def __init__(self, credentials: DeferredRefreshableCredentials) -> None:
        super().__init__()
        self._credentials = credentials

    def load(self) -> DeferredRefreshableCredentials:
        return self._credentials


def partner_central_session(
    config: PartnerCentralAccess, base: boto3.Session | None = None
) -> boto3.Session:
    """Session boto3 qui agit avec le rôle Partner Central de ``config``.

    ``base`` fournit les identifiants source : ceux du rôle d'exécution de
    l'agent sur AgentCore, ou ceux du développeur en local (stage ``demo``).
    Sans rôle à assumer, ``base`` est renvoyée telle quelle.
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
    """Client ``partnercentral-selling``, via le rôle Partner Central de ``config``."""
    return partner_central_session(config, base).client(
        "partnercentral-selling", region_name=config.region
    )
