"""Client for the AWS Partner Central MCP agent.

AWS hosts a conversational agent on Partner Central, exposed over MCP
(``ENDPOINT``, SigV4 service ``partnercentral-agents-mcp``, us-east-1 only).
It acts with the caller's identity: the client signs with the configured
Partner Central role, which is limited to the configured catalog. Two tools:

- ``sendMessage``: a natural-language question, or an answer to an approval
    request; a session (``session-<uuid>``, 48 h) keeps the context;
- ``getSession``: the state of the session, read only.

The server replies with a text block that holds JSON: ``status``
(``complete``, ``requires_approval`` or ``error``), ``sessionId`` and
``serverToolUse``, ``serverToolResult``, ``ASSISTANT_RESPONSE`` and
``tool_approval_request`` blocks. Every write stops on ``requires_approval``.
The ``tool_approval_request`` block carries, as JSON text, the write tool
(``tool_name``, for example ``opportunity_creator``), its identifier
(``tool_use_id``) and its parameters (``input``): that is the source used.
When this text is not JSON, the pending write is the tool call left without a
result, ``thinking`` excluded: a creation shows up as an empty ``thinking``,
which must never be confirmed blindly (observed on 2026-12-17). A session
stays open on the AWS side: another connection resumes it by its identifier
(``resume``), which allows confirming in the next run.

**The agent never approves on its own.** ``ask``, which Claude
uses, immediately rejects any requested write and returns it, so that it goes
through a proposal approved by a human. ``request_write`` and ``answer`` are
reserved for the human validation flow (``boond_partner_central.confirmation``):
there, a write is approved only after the salesperson confirms it in Boond.

Quotas per account: ``sendMessage`` 2 per minute (burst of 10), other calls
10 per minute. A call over quota (``-32004``) is retried after an increasing
wait.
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
from boond_partner_central.texts import DEFAULT_TEXTS

ENDPOINT = "https://partnercentral-agents-mcp.us-east-1.api.aws/mcp"
SERVICE = "partnercentral-agents-mcp"
TIMEOUT_SECONDS = 300.0
"""A reply from the AWS agent takes from a few seconds to a minute."""

LIMIT_EXCEEDED = -32004
RETRY_DELAYS_SECONDS = (15.0, 30.0, 60.0)
"""Waits before retrying a call rejected for exceeding the quota."""

PROCEED = (
    "Oui. Prépare maintenant cette écriture et demande son approbation par la plateforme, "
    "sans rien changer : la décision sera donnée en réponse à cette demande d'approbation."
)
"""Follow-up sent when the agent asks for confirmation in text instead of preparing the
write (observed on 2026-12-17). It is not an approval: the prepared write still waits
for the answer given by ``answer``."""

REJECTION = (
    "Refus automatique : {agent} n'écrit jamais dans Partner Central "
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
    """Error reply from the Partner Central MCP agent."""


@dataclass(frozen=True)
class PendingWrite:
    """Write that the AWS agent is waiting to see approved."""

    tool_use_id: str
    tool: str
    parameters: dict[str, Any]


@dataclass(frozen=True)
class Reply:
    session_id: str
    status: Status
    text: str
    tools: list[str]
    """Partner Central tools called by the AWS agent (thinking excluded)."""
    pending: list[PendingWrite]


def _payload(result: CallToolResult) -> dict[str, Any]:
    """JSON carried by the text block of the reply."""
    text = "".join(block.text for block in result.content if isinstance(block, TextContent))
    if result.is_error:
        raise PartnerCentralAgentError(text or "erreur sans message")
    payload: dict[str, Any] = json.loads(text)
    return payload


THINKING = "thinking"
"""Thinking of the AWS agent: never a write, even when left without a result."""


def _parameters(raw: Any) -> dict[str, Any]:
    """Parameters of a tool call: a JSON object, or the JSON text of an object."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return {"input": raw}
    return raw if isinstance(raw, dict) else {"input": raw}


def _approval(text: str) -> PendingWrite | None:
    """Write described by the text of a ``tool_approval_request`` block, if it is JSON."""
    try:
        request = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(request, dict) or not request.get("tool_use_id"):
        return None
    name = str(request.get("tool_name") or "inconnu")
    return PendingWrite(str(request["tool_use_id"]), name, _parameters(request.get("input") or {}))


def parse_reply(result: CallToolResult) -> Reply:
    """Reply of ``sendMessage``: text, tools called, pending writes."""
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
    """Conversation with the Partner Central MCP agent, on the configured catalog."""

    def __init__(
        self,
        client: ClientSession,
        catalog: str,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        name: str = DEFAULT_TEXTS.agent,
    ) -> None:
        self._client = client
        self._catalog = catalog
        self._sleep = sleep
        self._name = name
        self.session_id: str | None = None

    def resume(self, session_id: str | None) -> "PartnerCentralAgent":
        """Same connection, on the session ``session_id`` (``None``: a new session)."""
        agent = PartnerCentralAgent(self._client, self._catalog, self._sleep, self._name)
        agent.session_id = session_id
        return agent

    async def request_write(self, instruction: str) -> Reply:
        """Request a write and leave its approval request pending.

        Reserved for the human validation flow: the answer is given later by
        ``answer``, after the salesperson confirms. If the agent replies without
        preparing anything, it is prompted once more (``PROCEED``).
        """
        reply = await self._send([{"type": "text", "text": instruction}])
        if reply.status is Status.COMPLETE and not reply.pending:
            reply = await self._send([{"type": "text", "text": PROCEED}])
        return reply

    async def ask(self, question: str) -> Reply:
        """Ask ``question``; any write requested is rejected at once."""
        reply = await self._send([{"type": "text", "text": question}])
        rejection = REJECTION.format(agent=self._name)
        for write in reply.pending:
            await self.answer(write.tool_use_id, Decision.REJECT, rejection)
        return reply

    async def answer(
        self, tool_use_id: str, decision: Decision, message: str | None = None
    ) -> Reply:
        """Answer an approval request (human validation flow)."""
        block: dict[str, Any] = {
            "type": "tool_approval_response",
            "toolUseId": tool_use_id,
            "decision": decision.value,
        }
        if message:
            block["message"] = message
        return await self._send([block])

    async def session(self) -> dict[str, Any]:
        """State of the current session (history, variables)."""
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
    config: PartnerCentralAccess, base: boto3.Session, name: str = DEFAULT_TEXTS.agent
) -> AsyncIterator[PartnerCentralAgent]:
    """Partner Central MCP agent of ``config``, with its role assumed from ``base``.

    ``name``: name of our agent (``Texts.agent``), given when it refuses a write.
    """
    session = partner_central_session(config, base)
    async with signed_mcp_session(
        ENDPOINT, session, SERVICE, config.region, TIMEOUT_SECONDS
    ) as client:
        yield PartnerCentralAgent(client, config.catalog.value, name=name)
