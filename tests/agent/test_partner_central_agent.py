import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import boto3
import pytest
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolResult, TextContent
from partner import SANDBOX
from pc_fakes import SESSION, FakeClient, answered, done, result, said, use

from boond_partner_central.agent import partner_central_agent as module
from boond_partner_central.agent.partner_central_agent import (
    REJECTION,
    Decision,
    PartnerCentralAgent,
    PartnerCentralAgentError,
    PendingWrite,
    Status,
    parse_reply,
)

WRITE_REQUESTED = answered(
    use("t1", "thinking"),
    done("t1"),
    use("t2", "get_full_opportunity", opportunityId="O1"),
    done("t2"),
    use("t3", "update_opportunity_enhanced", opportunityId="O1", nextSteps="x"),
    {"type": "tool_approval_request", "content": {"text": "Approve the update?"}},
    status="requires_approval",
)


def test_a_complete_reply_gives_text_and_tools_without_thinking() -> None:
    reply = parse_reply(
        answered(
            use("t1", "thinking"),
            done("t1"),
            use("t2", "analyze_pipeline"),
            done("t2"),
            said("Il y a "),
            said("3 opportunités."),
        )
    )
    assert reply.session_id == SESSION
    assert reply.status is Status.COMPLETE
    assert reply.text == "Il y a \n3 opportunités."
    assert reply.tools == ["analyze_pipeline"]
    assert reply.pending == []


def test_the_pending_write_is_the_tool_use_without_result() -> None:
    reply = parse_reply(WRITE_REQUESTED)
    assert reply.status is Status.REQUIRES_APPROVAL
    assert reply.pending == [
        PendingWrite("t3", "update_opportunity_enhanced", {"opportunityId": "O1", "nextSteps": "x"})
    ]


def test_an_error_result_raises() -> None:
    with pytest.raises(PartnerCentralAgentError, match="catalog inconnu"):
        parse_reply(
            CallToolResult(
                content=[TextContent(type="text", text="catalog inconnu")], is_error=True
            )
        )
    with pytest.raises(PartnerCentralAgentError, match="sans message"):
        parse_reply(CallToolResult(content=[], is_error=True))


def agent(client: FakeClient, slept: list[float] | None = None) -> PartnerCentralAgent:
    async def sleep(seconds: float) -> None:
        if slept is not None:
            slept.append(seconds)

    return PartnerCentralAgent(client, "Sandbox", sleep)  # type: ignore[arg-type]


def test_questions_continue_the_same_session_on_the_stage_catalog() -> None:
    client = FakeClient(answered(said("un")), answered(said("deux")))
    pc = agent(client)
    assert asyncio.run(pc.ask("Première ?")).text == "un"
    assert asyncio.run(pc.ask("Seconde ?")).text == "deux"
    first, second = (arguments for _, arguments in client.calls)
    assert first == {"catalog": "Sandbox", "content": [{"type": "text", "text": "Première ?"}]}
    assert second["sessionId"] == SESSION
    assert pc.session_id == SESSION


def test_a_requested_write_is_rejected_at_once() -> None:
    client = FakeClient(WRITE_REQUESTED, answered(done("t3"), said("Mise à jour annulée.")))
    reply = asyncio.run(agent(client).ask("Change les prochaines étapes de O1"))
    assert [w.tool for w in reply.pending] == ["update_opportunity_enhanced"]
    name, arguments = client.calls[1]
    assert name == "sendMessage"
    assert arguments["sessionId"] == SESSION
    assert arguments["content"] == [
        {
            "type": "tool_approval_response",
            "toolUseId": "t3",
            "decision": "reject",
            "message": REJECTION.format(agent="Boond Co-sell Copilot"),
        }
    ]


def test_a_human_can_approve_without_message() -> None:
    client = FakeClient(answered(said("Fait.")))
    asyncio.run(agent(client).answer("t3", Decision.APPROVE))
    assert client.calls[0][1]["content"] == [
        {"type": "tool_approval_response", "toolUseId": "t3", "decision": "approve"}
    ]


def test_session_state_needs_an_open_session() -> None:
    client = FakeClient(answered(said("un")), result({"sessionId": SESSION, "eventCount": 3}))
    pc = agent(client)
    with pytest.raises(ValueError, match="aucune session"):
        asyncio.run(pc.session())
    asyncio.run(pc.ask("Question ?"))
    assert asyncio.run(pc.session())["eventCount"] == 3
    assert client.calls[1] == ("getSession", {"sessionId": SESSION, "catalog": "Sandbox"})


def test_quota_errors_are_retried_with_growing_waits() -> None:
    limit = MCPError(module.LIMIT_EXCEEDED, "Too many requests")
    slept: list[float] = []
    client = FakeClient(limit, limit, limit, answered(said("enfin")))
    assert asyncio.run(agent(client, slept).ask("Question ?")).text == "enfin"
    assert slept == list(module.RETRY_DELAYS_SECONDS)
    assert len(client.calls) == 4


def test_the_last_quota_error_and_other_errors_are_raised() -> None:
    limit = MCPError(module.LIMIT_EXCEEDED, "Too many requests")
    with pytest.raises(MCPError):
        asyncio.run(agent(FakeClient(limit, limit, limit, limit)).ask("Question ?"))
    denied = FakeClient(MCPError(-31004, "partnercentral:GetOpportunity manquant"))
    with pytest.raises(MCPError, match="GetOpportunity"):
        asyncio.run(agent(denied).ask("Question ?"))
    assert len(denied.calls) == 1


def test_the_agent_signs_with_the_stage_partner_central_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}
    config = SANDBOX
    role_session = boto3.Session(region_name="us-east-1")

    def assumed(stage: Any, base: boto3.Session) -> boto3.Session:
        seen["stage"] = stage
        return role_session

    @asynccontextmanager
    async def signed(
        url: str, session: boto3.Session, service: str, region: str, timeout: float
    ) -> AsyncIterator[FakeClient]:
        seen.update(url=url, session=session, service=service, region=region)
        yield FakeClient()

    monkeypatch.setattr(module, "partner_central_session", assumed)
    monkeypatch.setattr(module, "signed_mcp_session", signed)

    async def open_agent() -> PartnerCentralAgent:
        async with module.partner_central_agent(config, boto3.Session()) as pc:
            return pc

    pc = asyncio.run(open_agent())
    assert pc._catalog == "Sandbox"
    assert seen == {
        "stage": config,
        "url": "https://partnercentral-agents-mcp.us-east-1.api.aws/mcp",
        "session": role_session,
        "service": "partnercentral-agents-mcp",
        "region": "us-east-1",
    }


def approval_request(text: str) -> dict[str, Any]:
    return {"type": "tool_approval_request", "content": {"text": text}}


CREATION = {"payload": {"PartnerOpportunityIdentifier": "AO7", "Project": {"Title": "Data"}}}


def test_a_creation_is_read_from_the_approval_request_not_from_thinking() -> None:
    request = json.dumps(
        {"tool_use_id": "tooluse_c1", "tool_name": "opportunity_creator", "input": CREATION}
    )
    reply = parse_reply(
        answered(
            use("tooluse_c1", "thinking"),
            {"type": "citation", "content": {}},  # unknown block type: ignored
            approval_request(request),
            status="requires_approval",
        )
    )
    assert reply.pending == [PendingWrite("tooluse_c1", "opportunity_creator", CREATION)]
    assert reply.tools == []


@pytest.mark.parametrize(
    "text",
    ["Approve the creation?", "[1, 2]", json.dumps({"tool_name": "opportunity_creator"})],
)
def test_a_thinking_left_without_result_is_never_a_write(text: str) -> None:
    reply = parse_reply(
        answered(use("t1", "thinking"), approval_request(text), status="requires_approval")
    )
    assert reply.status is Status.REQUIRES_APPROVAL
    assert reply.pending == []


def test_an_approval_request_without_tool_name_is_still_answerable() -> None:
    request = json.dumps({"tool_use_id": "tooluse_c2", "input": "pas du JSON"})
    (write,) = parse_reply(answered(approval_request(request), status="requires_approval")).pending
    assert write == PendingWrite("tooluse_c2", "inconnu", {"input": "pas du JSON"})


def test_parameters_sent_as_json_text_are_decoded() -> None:
    def write(raw: Any) -> CallToolResult:
        return answered(
            {
                "type": "serverToolUse",
                "content": {"toolUseId": "t9", "name": "update_opportunity_enhanced", "input": raw},
            },
            status="requires_approval",
        )

    payload = '{"payload": {"Identifier": "O1", "LifeCycle": {"NextSteps": "x"}}}'
    assert parse_reply(write(payload)).pending[0].parameters == {
        "payload": {"Identifier": "O1", "LifeCycle": {"NextSteps": "x"}}
    }
    assert parse_reply(write("pas du JSON")).pending[0].parameters == {"input": "pas du JSON"}
    assert parse_reply(write("[1, 2]")).pending[0].parameters == {"input": [1, 2]}


def test_a_write_request_stays_pending_until_a_human_answers() -> None:
    client = FakeClient(WRITE_REQUESTED)
    reply = asyncio.run(agent(client).resume(None).request_write("Change O1"))
    assert reply.status is Status.REQUIRES_APPROVAL
    assert [w.tool_use_id for w in reply.pending] == ["t3"]
    assert len(client.calls) == 1  # no automatic rejection


def test_another_connection_resumes_a_session_by_its_id() -> None:
    client = FakeClient(answered(said("Fait.")))
    resumed = agent(client).resume(SESSION)
    asyncio.run(resumed.answer("t3", Decision.APPROVE))
    assert client.sent() == [
        {
            "session": SESSION,
            "content": [
                {"type": "tool_approval_response", "toolUseId": "t3", "decision": "approve"}
            ],
        }
    ]
