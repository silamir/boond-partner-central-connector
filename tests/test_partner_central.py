from datetime import UTC, datetime, timedelta
from typing import Any

import boto3
import pytest
from botocore.stub import Stubber
from partner import PRODUCTION, SANDBOX, Access

from boond_partner_central.partner_central import (
    SESSION_NAME,
    PartnerCentralAccess,
    partner_central_session,
    selling_client,
)

ASSUMED_KEY = "ASIAASSUMEDEXAMPLE"
ASSUMED_TOKEN = "token-assumed"


def assume_role_params(config: PartnerCentralAccess) -> dict[str, Any]:
    params = {"RoleArn": config.partner_central_role_arn, "RoleSessionName": SESSION_NAME}
    if config.partner_central_external_id is not None:
        params["ExternalId"] = config.partner_central_external_id
    return params


def stubbed_base(
    config: PartnerCentralAccess, monkeypatch: pytest.MonkeyPatch
) -> tuple[boto3.Session, list[str]]:
    """Session source dont le client STS répond par un AssumeRole simulé.

    Renvoie aussi la liste des appels STS, pour vérifier quand ils ont lieu.
    """
    base = boto3.Session(
        aws_access_key_id="AKIDBASEEXAMPLE00",
        aws_secret_access_key="secret-base",
        region_name="us-east-1",
    )
    calls: list[str] = []
    real_client = base.client

    def client(service_name: str, *args: Any, **kwargs: Any) -> Any:
        created = real_client(service_name, *args, **kwargs)  # type: ignore[call-overload]
        if service_name == "sts":
            calls.append(service_name)
            stubber = Stubber(created)
            stubber.add_response(
                "assume_role",
                {
                    "Credentials": {
                        "AccessKeyId": ASSUMED_KEY,
                        "SecretAccessKey": "secret-assumed",
                        "SessionToken": ASSUMED_TOKEN,
                        "Expiration": datetime.now(UTC) + timedelta(hours=1),
                    },
                    "AssumedRoleUser": {
                        "AssumedRoleId": "AROAEXAMPLE0000000000:boond-partner-central",
                        "Arn": f"{config.partner_central_role_arn}/{SESSION_NAME}",
                    },
                },
                assume_role_params(config),
            )
            stubber.activate()
        return created

    monkeypatch.setattr(base, "client", client)
    return base, calls


@pytest.mark.parametrize("config", [SANDBOX, PRODUCTION])
def test_session_assumes_the_stage_role_with_external_id(
    config: Access, monkeypatch: pytest.MonkeyPatch
) -> None:
    base, calls = stubbed_base(config, monkeypatch)

    credentials = partner_central_session(config, base).get_credentials()
    assert credentials is not None
    frozen = credentials.get_frozen_credentials()

    assert frozen.access_key == ASSUMED_KEY
    assert frozen.token == ASSUMED_TOKEN
    assert calls == ["sts"]


def test_external_id_is_optional(monkeypatch: pytest.MonkeyPatch) -> None:
    config = Access(partner_central_external_id=None)
    base, calls = stubbed_base(config, monkeypatch)

    credentials = partner_central_session(config, base).get_credentials()
    assert credentials is not None
    assert credentials.get_frozen_credentials().access_key == ASSUMED_KEY
    assert calls == ["sts"]


def test_without_role_the_agent_calls_with_its_own_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = Access(partner_central_role_arn=None)
    base, calls = stubbed_base(config, monkeypatch)

    assert partner_central_session(config, base) is base
    assert selling_client(config, base).meta.region_name == "us-east-1"
    assert calls == []


def test_role_is_assumed_lazily_not_at_creation(monkeypatch: pytest.MonkeyPatch) -> None:
    config = SANDBOX
    base, calls = stubbed_base(config, monkeypatch)
    partner_central_session(config, base)
    assert calls == []


def test_selling_client_targets_us_east_1(monkeypatch: pytest.MonkeyPatch) -> None:
    config = SANDBOX
    base, _ = stubbed_base(config, monkeypatch)
    client = selling_client(config, base)
    assert client.meta.region_name == "us-east-1"
    assert client.meta.service_model.service_name == "partnercentral-selling"


def test_missing_source_credentials_is_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    base = boto3.Session(region_name="us-east-1")
    monkeypatch.setattr(base, "get_credentials", lambda: None)
    with pytest.raises(RuntimeError, match="identifiant AWS source"):
        partner_central_session(SANDBOX, base)
