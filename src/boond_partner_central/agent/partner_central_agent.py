"""Client de l'agent MCP Partner Central d'AWS (PC-02).

AWS héberge un agent conversationnel sur Partner Central, exposé en MCP
(``ENDPOINT``, service SigV4 ``partnercentral-agents-mcp``, us-east-1 seulement).
Il agit avec l'identité de l'appelant : le client signe avec le rôle Partner
Central du stage, limité au catalog de ce stage. Deux outils :

- ``sendMessage`` : question en langage naturel, ou réponse à une demande
    d'approbation ; une session (``session-<uuid>``, 48 h) garde le contexte ;
- ``getSession`` : état de la session, en lecture.

Le serveur répond par un bloc texte qui contient du JSON : ``status``
(``complete``, ``requires_approval`` ou ``error``), ``sessionId`` et des blocs
``serverToolUse``, ``serverToolResult``, ``ASSISTANT_RESPONSE`` et
``tool_approval_request``. Toute écriture s'arrête sur ``requires_approval``.
Le bloc ``tool_approval_request`` porte, en texte JSON, l'outil d'écriture
(``tool_name``, par exemple ``opportunity_creator``), son identifiant
(``tool_use_id``) et ses paramètres (``input``) : c'est la source retenue.
Quand ce texte n'est pas du JSON, l'écriture en attente est l'appel d'outil
resté sans résultat, hors ``thinking`` : une création se présente comme un
``thinking`` vide, qu'il ne faut jamais confirmer à l'aveugle (constaté le
17/12/2026). Une session reste ouverte côté AWS : une autre connexion la
reprend par son identifiant (``resume``), ce qui permet de confirmer au run
suivant.

**Boond Co-sell Copilot n'approuve jamais de lui-même.** ``ask``, que Claude
utilise, refuse aussitôt toute écriture demandée et la renvoie, pour qu'elle
passe par une proposition validée par un humain. ``request_write`` et
``answer`` sont réservés au parcours de validation humaine
(``boond_partner_central.confirmation``) : une écriture n'y est approuvée qu'après la
confirmation du commercial dans Boond.

Quotas par compte : ``sendMessage`` 2 par minute (pointe à 10), les autres
appels 10 par minute. Un dépassement (``-32004``) est rejoué après une attente
croissante.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import boto3
from mcp import ClientSession
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolResult, TextContent

from boond_partner_central.agent.sigv4 import signed_mcp_session
from boond_partner_central.partner_central import PartnerCentralAccess, partner_central_session

ENDPOINT = "https://partnercentral-agents-mcp.us-east-1.api.aws/mcp"
SERVICE = "partnercentral-agents-mcp"
TIMEOUT_SECONDS = 300.0
"""Une réponse de l'agent AWS prend de quelques secondes à une minute."""

LIMIT_EXCEEDED = -32004
RETRY_DELAYS_SECONDS = (15.0, 30.0, 60.0)
"""Attentes avant de rejouer un appel refusé pour quota dépassé."""

PROCEED = (
    "Oui. Prépare maintenant cette écriture et demande son approbation par la plateforme, "
    "sans rien changer : la décision sera donnée en réponse à cette demande d'approbation."
)
"""Relance quand l'agent demande la confirmation en texte au lieu de préparer l'écriture
(constaté le 17/12/2026). Ce n'est pas une approbation : l'écriture préparée attend
toujours la réponse donnée par ``answer``."""

REJECTION = (
    "Refus automatique : Boond Co-sell Copilot n'écrit jamais dans Partner Central "
    "sans la validation d'un humain."
)


class Status(StrEnum):
    COMPLETE = "complete"
    REQUIRES_APPROVAL = "requires_approval"
    ERROR = "error"


class Decision(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"
    OVERRIDE = "override"


class PartnerCentralAgentError(RuntimeError):
    """Réponse en erreur de l'agent MCP Partner Central."""


@dataclass(frozen=True)
class PendingWrite:
    """Écriture que l'agent AWS attend de voir approuvée."""

    tool_use_id: str
    tool: str
    parameters: dict[str, Any]


@dataclass(frozen=True)
class Reply:
    session_id: str
    status: Status
    text: str
    tools: list[str]
    """Outils Partner Central appelés par l'agent AWS (hors réflexion)."""
    pending: list[PendingWrite]


def _payload(result: CallToolResult) -> dict[str, Any]:
    """JSON porté par le bloc texte de la réponse."""
    text = "".join(block.text for block in result.content if isinstance(block, TextContent))
    if result.is_error:
        raise PartnerCentralAgentError(text or "erreur sans message")
    payload: dict[str, Any] = json.loads(text)
    return payload


THINKING = "thinking"
"""Réflexion de l'agent AWS : jamais une écriture, même restée sans résultat."""


def _parameters(raw: Any) -> dict[str, Any]:
    """Paramètres d'un appel d'outil : objet JSON, ou texte JSON d'un objet."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return {"input": raw}
    return raw if isinstance(raw, dict) else {"input": raw}


def _approval(text: str) -> PendingWrite | None:
    """Écriture décrite par le texte d'un bloc ``tool_approval_request``, s'il est en JSON."""
    try:
        request = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(request, dict) or not request.get("tool_use_id"):
        return None
    name = str(request.get("tool_name") or "inconnu")
    return PendingWrite(str(request["tool_use_id"]), name, _parameters(request.get("input") or {}))


def parse_reply(result: CallToolResult) -> Reply:
    """Réponse de ``sendMessage`` : texte, outils appelés, écritures en attente."""
    payload = _payload(result)
    uses: dict[str, tuple[str, dict[str, Any]]] = {}
    done: set[str] = set()
    texts: list[str] = []
    approvals: list[PendingWrite] = []
    for block in payload.get("content", []):
        content = block.get("content") or {}
        kind = block.get("type")
        if kind == "serverToolUse":
            uses[content["toolUseId"]] = (content["name"], _parameters(content.get("input") or {}))
        elif kind == "serverToolResult":
            done.add(content["toolUseId"])
        elif kind == "ASSISTANT_RESPONSE":
            texts.append(content.get("text", ""))
        elif kind == "tool_approval_request":
            approval = _approval(str(content.get("text") or ""))
            if approval is not None:
                approvals.append(approval)
    status = Status(payload["status"])
    pending: list[PendingWrite] = []
    if status is Status.REQUIRES_APPROVAL:
        pending = approvals or [
            PendingWrite(tool_use_id, name, parameters)
            for tool_use_id, (name, parameters) in uses.items()
            if tool_use_id not in done and name != THINKING
        ]
    return Reply(
        session_id=payload["sessionId"],
        status=status,
        text="\n".join(texts).strip(),
        tools=[name for name, _ in uses.values() if name != THINKING],
        pending=pending,
    )


class PartnerCentralAgent:
    """Conversation avec l'agent MCP Partner Central, sur le catalog du stage."""

    def __init__(
        self,
        client: ClientSession,
        catalog: str,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._client = client
        self._catalog = catalog
        self._sleep = sleep
        self.session_id: str | None = None

    def resume(self, session_id: str | None) -> "PartnerCentralAgent":
        """Même connexion, sur la session ``session_id`` (``None`` : nouvelle session)."""
        agent = PartnerCentralAgent(self._client, self._catalog, self._sleep)
        agent.session_id = session_id
        return agent

    async def request_write(self, instruction: str) -> Reply:
        """Demande une écriture et laisse sa demande d'approbation en attente.

        Réservé au parcours de validation humaine : la réponse est donnée plus
        tard par ``answer``, après la confirmation du commercial. Si l'agent
        répond sans rien préparer, il est relancé une fois (``PROCEED``).
        """
        reply = await self._send([{"type": "text", "text": instruction}])
        if reply.status is Status.COMPLETE and not reply.pending:
            reply = await self._send([{"type": "text", "text": PROCEED}])
        return reply

    async def ask(self, question: str) -> Reply:
        """Pose ``question`` ; toute écriture demandée est aussitôt refusée."""
        reply = await self._send([{"type": "text", "text": question}])
        for write in reply.pending:
            await self.answer(write.tool_use_id, Decision.REJECT, REJECTION)
        return reply

    async def answer(
        self, tool_use_id: str, decision: Decision, message: str | None = None
    ) -> Reply:
        """Répond à une demande d'approbation (parcours de validation humaine)."""
        block: dict[str, Any] = {
            "type": "tool_approval_response",
            "toolUseId": tool_use_id,
            "decision": decision.value,
        }
        if message:
            block["message"] = message
        return await self._send([block])

    async def session(self) -> dict[str, Any]:
        """État de la session en cours (historique, variables)."""
        if self.session_id is None:
            raise ValueError("aucune session ouverte avec l'agent Partner Central")
        arguments = {"sessionId": self.session_id, "catalog": self._catalog}
        return _payload(await self._call("getSession", arguments))

    async def _send(self, content: list[dict[str, Any]]) -> Reply:
        arguments: dict[str, Any] = {"catalog": self._catalog, "content": content}
        if self.session_id:
            arguments["sessionId"] = self.session_id
        reply = parse_reply(await self._call("sendMessage", arguments))
        self.session_id = reply.session_id
        return reply

    async def _call(self, name: str, arguments: dict[str, Any]) -> CallToolResult:
        for delay in RETRY_DELAYS_SECONDS:
            try:
                return await self._client.call_tool(name, arguments)
            except MCPError as error:
                if error.code != LIMIT_EXCEEDED:
                    raise
                await self._sleep(delay)
        return await self._client.call_tool(name, arguments)


@asynccontextmanager
async def partner_central_agent(
    config: PartnerCentralAccess, base: boto3.Session
) -> AsyncIterator[PartnerCentralAgent]:
    """Agent MCP Partner Central de ``config``, avec son rôle assumé depuis ``base``."""
    session = partner_central_session(config, base)
    async with signed_mcp_session(
        ENDPOINT, session, SERVICE, config.region, TIMEOUT_SECONDS
    ) as client:
        yield PartnerCentralAgent(client, config.catalog.value)
