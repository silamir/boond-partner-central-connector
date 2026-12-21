"""Sessions MCP signées en SigV4 (Signature Version 4 d'AWS).

Deux serveurs MCP de l'agent n'acceptent que des requêtes signées : la Gateway
AgentCore du serveur MCP Boond (service ``bedrock-agentcore``) et l'agent MCP
Partner Central d'AWS (service ``partnercentral-agents-mcp``). Les deux parlent
le transport HTTP « streamable » de MCP.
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
    """Signe chaque requête HTTP pour ``service`` avec les identifiants courants de ``session``."""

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
    """Session MCP initialisée sur ``url``, chaque requête signée pour ``service``."""
    http = httpx2.AsyncClient(auth=AwsSigV4(session, service, region), timeout=timeout)
    async with (
        http,
        streamable_http_client(url, http_client=http) as (read, write, *_),
        ClientSession(read, write) as client,
    ):
        await client.initialize()
        yield client
