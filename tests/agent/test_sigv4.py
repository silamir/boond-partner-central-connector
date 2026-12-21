import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast

import boto3
import httpx2
import pytest

from boond_partner_central.agent import sigv4
from boond_partner_central.agent.sigv4 import AwsSigV4, signed_mcp_session

URL = "https://mcp.example.com/mcp"


@pytest.mark.parametrize("service", ["bedrock-agentcore", "partnercentral-agents-mcp"])
@pytest.mark.parametrize("token", ["jeton", None])
def test_requests_are_signed_for_the_service(service: str, token: str | None) -> None:
    session = boto3.Session(
        aws_access_key_id="AKIDEXAMPLE",
        aws_secret_access_key="secret",
        aws_session_token=token,
        region_name="us-east-1",
    )
    request = httpx2.Request(
        "POST", URL, content=b"{}", headers={"Content-Type": "application/json"}
    )
    signed = next(AwsSigV4(session, service, "us-east-1").auth_flow(request))
    authorization = signed.headers["Authorization"]
    assert authorization.startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/")
    assert f"/us-east-1/{service}/aws4_request" in authorization
    assert signed.headers.get("X-Amz-Security-Token") == token
    assert signed.headers["X-Amz-Date"]


def test_signing_without_credentials_fails() -> None:
    session = cast(boto3.Session, SimpleNamespace(get_credentials=lambda: None))
    request = httpx2.Request("POST", URL, content=b"{}")
    with pytest.raises(RuntimeError, match="identifiant AWS pour signer les appels à svc"):
        next(AwsSigV4(session, "svc", "us-east-1").auth_flow(request))


def test_session_is_initialized_over_a_signed_http_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    @asynccontextmanager
    async def transport(url: str, *, http_client: httpx2.AsyncClient) -> AsyncIterator[Any]:
        seen["url"] = url
        seen["auth"] = http_client.auth
        seen["timeout"] = http_client.timeout.read
        yield ("read", "write", "extra")

    class Session:
        def __init__(self, read: str, write: str) -> None:
            seen["streams"] = (read, write)

        async def __aenter__(self) -> "Session":
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        async def initialize(self) -> None:
            seen["initialized"] = True

    monkeypatch.setattr(sigv4, "streamable_http_client", transport)
    monkeypatch.setattr(sigv4, "ClientSession", Session)

    async def open_session() -> Any:
        async with signed_mcp_session(URL, boto3.Session(), "svc", "us-east-1", 42.0) as client:
            return client

    assert isinstance(asyncio.run(open_session()), Session)
    assert seen["url"] == URL
    assert isinstance(seen["auth"], AwsSigV4)
    assert seen["timeout"] == 42.0
    assert seen["streams"] == ("read", "write")
    assert seen["initialized"]
