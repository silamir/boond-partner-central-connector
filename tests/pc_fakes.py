"""Agent MCP Partner Central simulé : réponses préparées, au format réel du serveur."""

import json
from typing import Any, cast

from mcp import ClientSession
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolResult, TextContent

from boond_partner_central.agent.partner_central_agent import PartnerCentralAgent

SESSION = "session-550e8400-e29b-41d4-a716-446655440000"


def result(payload: dict[str, Any], is_error: bool = False) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload))], is_error=is_error
    )


def use(tool_use_id: str, name: str, **parameters: Any) -> dict[str, Any]:
    return {
        "type": "serverToolUse",
        "content": {"toolUseId": tool_use_id, "name": name, "input": parameters},
    }


def done(tool_use_id: str) -> dict[str, Any]:
    return {"type": "serverToolResult", "content": {"toolUseId": tool_use_id, "status": "ok"}}


def said(text: str) -> dict[str, Any]:
    return {"type": "ASSISTANT_RESPONSE", "content": {"text": text}}


def answered(
    *blocks: dict[str, Any], status: str = "complete", session: str = SESSION
) -> CallToolResult:
    return result({"sessionId": session, "status": status, "content": list(blocks)})


class FakeClient:
    """Client MCP qui rejoue des réponses (ou des erreurs) préparées."""

    def __init__(self, *answers: CallToolResult | MCPError) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> CallToolResult:
        self.calls.append((name, arguments))
        answer = self.answers.pop(0)
        if isinstance(answer, MCPError):
            raise answer
        return answer

    def sent(self) -> list[dict[str, Any]]:
        """Blocs envoyés par chaque ``sendMessage``, avec la session visée."""
        return [
            {"session": arguments.get("sessionId"), "content": arguments["content"]}
            for name, arguments in self.calls
            if name == "sendMessage"
        ]


PAYLOAD = '{"payload": {"Identifier": "O1", "LifeCycle": {"NextSteps": "Atelier"}}}'


def write_requested(tool_use_id: str = "tooluse_1", session: str = SESSION) -> CallToolResult:
    """Partner Central prépare une écriture et attend une approbation."""
    return answered(
        use("t0", "get_full_opportunity", Identifier="O1"),
        done("t0"),
        {
            "type": "serverToolUse",
            "content": {
                "toolUseId": tool_use_id,
                "name": "update_opportunity_enhanced",
                "input": PAYLOAD,
            },
        },
        status="requires_approval",
        session=session,
    )


WRITTEN = answered(done("tooluse_1"), said("Opportunité O1 mise à jour."))


def agent_over(*answers: CallToolResult | MCPError) -> tuple[PartnerCentralAgent, FakeClient]:
    """Vrai client Partner Central, branché sur des réponses préparées, sans attente."""
    client = FakeClient(*answers)

    async def no_wait(seconds: float) -> None:
        return None

    return PartnerCentralAgent(cast(ClientSession, client), "Sandbox", no_wait), client


def approvals(client: FakeClient) -> list[str]:
    """Appels d'outil approuvés, dans l'ordre."""
    return [
        block["toolUseId"]
        for message in client.sent()
        for block in message["content"]
        if block.get("type") == "tool_approval_response" and block["decision"] == "approve"
    ]
