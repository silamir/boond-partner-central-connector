import asyncio
from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

import boto3
import pytest
from agent_fakes import FakeClaude, FakeReader, message, text, tool_use
from anthropic import AsyncAnthropicBedrockMantle
from boond_fakes import FakeBoond
from mcp.types import Tool

from boond_partner_central.account_sources import Sources
from boond_partner_central.agent.loop import (
    CLAUDE_MODEL,
    Request,
    Toolbox,
    bedrock_claude,
    converse,
)
from boond_partner_central.agent.map_tools import AccountMaps
from boond_partner_central.agent.prompts import Mode, system_prompt
from boond_partner_central.agent.tools import Proposals
from boond_partner_central.mappings import MappingStore
from boond_partner_central.settings import Scope, Settings

if TYPE_CHECKING:
    from types_boto3_dynamodb.service_resource import Table

STATES: Mapping[int, str] = {1: "Qualified", 2: "Launched", 3: "Closed Lost"}
SETTINGS = Settings(partner="Exemple Conseil", boond_states=STATES, aws_tool="AWS")
SYSTEM = system_prompt(SETTINGS)


def proposals(table: "Table") -> Proposals:
    return Proposals(MappingStore(table), dry_run=True)


def test_converse_reports_tool_calls_and_final_text(table: "Table") -> None:
    claude = FakeClaude(
        message("tool_use", tool_use("pc_list_leads"), tool_use("boond___boond_find")),
        message("tool_use", tool_use("pc_list_leads")),
        message("end_turn", text("## Compte rendu"), text("2 leads lus.")),
    )
    outcome = asyncio.run(
        converse(
            Request(Mode.SYNC, limit=5), cast(Any, claude), [], proposals(table), system=SYSTEM
        )
    )
    assert outcome.text == "## Compte rendu\n2 leads lus."
    assert outcome.stop_reason == "end_turn"
    assert outcome.model == CLAUDE_MODEL
    assert outcome.tool_calls == {"pc_list_leads": 2, "boond___boond_find": 1}
    assert outcome.iterations == 3
    assert outcome.dry_run
    assert outcome.usage == {
        "input_tokens": 3,
        "output_tokens": 3,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
    }


def test_request_uses_opus_with_explicit_effort_and_caching(table: "Table") -> None:
    claude = FakeClaude(message("end_turn", text("ok")))
    asyncio.run(
        converse(
            Request(Mode.SYNC, limit=5), cast(Any, claude), [], proposals(table), system=SYSTEM
        )
    )
    sent = claude.requests[0]
    assert sent["model"] == "anthropic.claude-opus-5-5"
    assert sent["system"] == SYSTEM
    assert sent["output_config"] == {"effort": "high"}
    assert sent["cache_control"] == {"type": "ephemeral"}
    assert sent["max_iterations"] == 40
    assert "au plus 5 éléments" in sent["messages"][0]["content"]
    assert "thinking" not in sent
    assert "tool_choice" not in sent


def test_another_model_can_be_evaluated(table: "Table") -> None:
    claude = FakeClaude(message("end_turn", text("ok")))
    model = "anthropic.claude-sonnet-5-5"
    request = Request(Mode.CHAT, question="?", model=model)
    asyncio.run(converse(request, cast(Any, claude), [], proposals(table), system=SYSTEM))
    assert claude.requests[0]["model"] == model


def test_a_refusal_returns_no_text(table: "Table") -> None:
    claude = FakeClaude(message("refusal", text("partiel")))
    request = Request(Mode.CHAT, question="?")
    outcome = asyncio.run(converse(request, cast(Any, claude), [], proposals(table), system=SYSTEM))
    assert outcome.stop_reason == "refusal"
    assert outcome.text == ""


def test_no_message_at_all_is_an_error(table: "Table") -> None:
    with pytest.raises(RuntimeError, match="aucun message"):
        asyncio.run(
            converse(
                Request(Mode.SYNC), cast(Any, FakeClaude()), [], proposals(table), system=SYSTEM
            )
        )


def test_claude_client_uses_the_session_credentials() -> None:
    session = boto3.Session(
        aws_access_key_id="AKIDEXAMPLE", aws_secret_access_key="secret", region_name="us-east-1"
    )
    assert isinstance(bedrock_claude(session, "us-east-1"), AsyncAnthropicBedrockMantle)


def test_claude_client_needs_credentials() -> None:
    session = cast(boto3.Session, type("NoCredentials", (), {"get_credentials": lambda _: None})())
    with pytest.raises(RuntimeError, match="identifiant"):
        bedrock_claude(session, "us-east-1")


def toolbox(table: "Table") -> Toolbox:
    boond, reader, store = cast(Any, FakeBoond()), cast(Any, FakeReader()), MappingStore(table)
    gateway_tools = [
        Tool(name=f"boond___{name}", input_schema={"type": "object", "properties": {}})
        for name in ("boond_opportunities_search", "boond_opportunities_update")
    ]
    maps = AccountMaps(Sources(boond, reader, store), SETTINGS)
    proposals = Proposals(store, dry_run=True)
    return Toolbox(boond, gateway_tools, reader, proposals, maps, cast(Any, object()), SETTINGS)


def test_the_system_prompt_names_the_partner_and_its_aws_tool(table: "Table") -> None:
    system = toolbox(table).system
    assert system == SYSTEM
    assert "Exemple Conseil" in system and "outil « AWS »" in system


def test_claude_reads_boond_but_never_writes_to_it(table: "Table") -> None:
    names = [tool.name for tool in toolbox(table).tools(Mode.SYNC)]
    assert "boond___boond_opportunities_search" in names
    assert "boond___boond_opportunities_update" not in names
    assert {"propose", "pc_assistant", "account_map", "pipeline_gaps"} <= set(names)
    assert "pending_invitations" in names


def test_the_toolbox_puts_the_proposals_in_the_scope_of_the_settings(table: "Table") -> None:
    box = toolbox(table)
    scope = Scope(managers=(10,))
    replace(box, settings=replace(SETTINGS, scope=scope)).tools(Mode.SYNC)
    assert box.proposals.perimeter is not None and box.proposals.perimeter.scope == scope


def test_a_digest_cannot_propose(table: "Table") -> None:
    names = [tool.name for tool in toolbox(table).tools(Mode.DIGEST)]
    assert not [name for name in names if name.startswith("propose")]
    assert "account_map" in names
