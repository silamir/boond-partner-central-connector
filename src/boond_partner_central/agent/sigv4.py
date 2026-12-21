"""MCP sessions signed with SigV4 (AWS Signature Version 4).

Two of the agent's MCP servers accept only signed requests: the AgentCore
Gateway of the Boond MCP server (service ``bedrock-agentcore``) and the AWS
Partner Central MCP agent (service ``partnercentral-agents-mcp``). Both use
the MCP Streamable HTTP transport.
"""

from collections.abc import AsyncIterator, Generator
from contextlib import asynccontextmanager

import boto3
import httpx2
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


class AwsSigV4(httpx2.Auth):
    """Sign each HTTP request for ``service`` with the current credentials of ``session``."""

    requires_request_body = True

    def __init__(self, session: boto3.Session, service: str, region: str) -> None:
        self._session = session
        self._service = service
        self._region = region

    def auth_flow(self, request: httpx2.Request) -> Generator[httpx2.Request, httpx2.Response]:
        credentials = self._session.get_credentials()
        if credentials is None:
            raise RuntimeError(f"aucun identifiant AWS pour signer les appels à {self._service}")
        signed = AWSRequest(
            method=request.method,
            url=str(request.url),
            data=request.content,
            headers={"Content-Type": request.headers.get("Content-Type", "application/json")},
        )
        frozen = credentials.get_frozen_credentials()
        SigV4Auth(frozen, self._service, self._region).add_auth(signed)
        for name in ("Authorization", "X-Amz-Date", "X-Amz-Security-Token"):
            if name in signed.headers:
                request.headers[name] = signed.headers[name]
        yield request


@asynccontextmanager
async def signed_mcp_session(
    url: str, session: boto3.Session, service: str, region: str, timeout: float
) -> AsyncIterator[ClientSession]:
    """MCP session initialized on ``url``, each request signed for ``service``."""
    http = httpx2.AsyncClient(auth=AwsSigV4(session, service, region), timeout=timeout)
    async with (
        http,
        streamable_http_client(url, http_client=http) as (read, write, *_),
        ClientSession(read, write) as client,
    ):
        await client.initialize()
        yield client
