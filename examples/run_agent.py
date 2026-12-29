"""Run the example agent once, from your machine.

One run of Claude with the connector's tools (README, "Run the example agent").
By default the run is dry: Claude reads Boond and Partner Central and reports what
it would propose, and nothing is written anywhere. With ``--write``, the run first
carries over the decisions salespeople took in Boond (validations, confirmations,
ACE writes, pipeline fixes, new leads), then posts Claude's new proposals in Boond
for a salesperson to validate.

Usage::

    uv run python examples/run_agent.py synchro
    uv run python examples/run_agent.py synchro --write
    uv run python examples/run_agent.py synthese
    uv run python examples/run_agent.py conversation --question "Which ACE opportunities are late?"

Configuration comes from environment variables, listed in ``ENVIRONMENT``.
"""

import argparse
import asyncio
import json
import os
import sys
from dataclasses import dataclass, fields, is_dataclass
from datetime import UTC, datetime
from typing import Any

import boto3

from boond_partner_central.account_sources import Sources
from boond_partner_central.ace_draft import DEFAULT_SOLUTION
from boond_partner_central.ace_write import follow_ups, report_in_boond, request_ace_writes, targets
from boond_partner_central.agent.boond_gateway import boond_gateway, list_all_tools
from boond_partner_central.agent.loop import (
    Conversation,
    Request,
    Toolbox,
    bedrock_claude,
    converse,
)
from boond_partner_central.agent.map_tools import AccountMaps
from boond_partner_central.agent.partner_central_agent import partner_central_agent
from boond_partner_central.agent.prompts import Mode
from boond_partner_central.agent.tools import Proposals
from boond_partner_central.confirmation import Relay, sync_confirmations
from boond_partner_central.invitations import notify_invitations
from boond_partner_central.lead_boond import write_validated_leads
from boond_partner_central.mappings import MappingStore, boond
from boond_partner_central.partner_central import Catalog, selling_client
from boond_partner_central.partner_central_reader import PartnerCentralReader
from boond_partner_central.pipeline_write import request_pipeline_writes
from boond_partner_central.prospect_sync import ProspectDesk, ProspectWriter
from boond_partner_central.prospect_tracking import follow_prospects
from boond_partner_central.review import sync_decisions
from boond_partner_central.review_queue import BoondReviewQueue
from boond_partner_central.settings import Settings
from boond_partner_central.texts import DEFAULT_TEXTS, Texts

ENVIRONMENT = {
    "BOOND_GATEWAY_URL": "MCP URL of the AgentCore Gateway in front of the Boond MCP server",
    "MAPPINGS_TABLE": "DynamoDB table of links and proposals",
    "PARTNER_NAME": "your company, as Claude should name it",
    "AGENT_NAME": 'name of the agent in Boond and for Claude (default "Boond Co-sell Copilot")',
    "BOOND_STATES": 'JSON map of Boond opportunity states to ACE stages, e.g. {"28": "Qualified"}',
    "PARTNER_SOLUTION": "solution declared in each ACE draft (optional)",
    "BOOND_AWS_TOOL": 'Boond tool that marks an opportunity as involving AWS (default "aws")',
    "BOOND_VALIDATOR_RESOURCE": "Boond resource that validates leads with no company (optional)",
    "PARTNER_CENTRAL_CATALOG": 'Partner Central catalog: "Sandbox" (default) or "AWS"',
    "PARTNER_CENTRAL_ROLE_ARN": "role to assume in the Partner Central account (optional)",
    "PARTNER_CENTRAL_EXTERNAL_ID": "external ID of that role (optional)",
    "AWS_REGION": 'region of Bedrock, the Gateway and DynamoDB (default "us-east-1")',
}
MODES = {mode.value: mode for mode in (Mode.SYNC, Mode.DIGEST, Mode.CHAT)}


@dataclass(frozen=True)
class Access:
    """Where to reach Partner Central (``PartnerCentralAccess``)."""

    region: str
    catalog: Catalog
    partner_central_role_arn: str | None = None
    partner_central_external_id: str | None = None


def required(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        sys.exit(f"Set {name}: {ENVIRONMENT[name]}.")
    return value


def settings_from_environment() -> Settings:
    states = json.loads(required("BOOND_STATES"))
    return Settings(
        partner=required("PARTNER_NAME"),
        boond_states={int(state): stage for state, stage in states.items()},
        solution=os.environ.get("PARTNER_SOLUTION") or DEFAULT_SOLUTION,
        aws_tool=os.environ.get("BOOND_AWS_TOOL") or "aws",
        # Flags and texts of the Boond actions: other arguments of ``Texts``.
        texts=Texts(agent=os.environ.get("AGENT_NAME") or DEFAULT_TEXTS.agent),
    )


def access_from_environment() -> Access:
    return Access(
        region=os.environ.get("AWS_REGION") or "us-east-1",
        catalog=Catalog(os.environ.get("PARTNER_CENTRAL_CATALOG") or Catalog.SANDBOX),
        partner_central_role_arn=os.environ.get("PARTNER_CENTRAL_ROLE_ARN") or None,
        partner_central_external_id=os.environ.get("PARTNER_CENTRAL_EXTERNAL_ID") or None,
    )


def counts(result: Any) -> dict[str, Any]:
    """Counters of a write step: the length of each list, the other fields as they are."""
    if not is_dataclass(result):
        return {}
    values = {field.name: getattr(result, field.name) for field in fields(result)}
    return {
        name: len(v) if isinstance(v, list | tuple | set | dict) else v
        for name, v in values.items()
    }


async def run(request: Request) -> tuple[Conversation, dict[str, dict[str, Any]]]:
    """One run of ``request``: carry over Boond decisions (with ``--write``), then Claude."""
    settings, access = settings_from_environment(), access_from_environment()
    gateway_url, table_name = required("BOOND_GATEWAY_URL"), required("MAPPINGS_TABLE")
    validator = os.environ.get("BOOND_VALIDATOR_RESOURCE")
    aws = boto3.Session(region_name=access.region)
    reader = PartnerCentralReader.for_stage(access, aws)
    store = MappingStore(aws.resource("dynamodb").Table(table_name))
    claude = bedrock_claude(aws, access.region)
    steps: dict[str, dict[str, Any]] = {}
    async with (
        boond_gateway(gateway_url, aws, access.region) as gateway,
        partner_central_agent(access, aws, settings.texts.agent) as assistant,
    ):
        gateway_tools = await list_all_tools(gateway)
        queue = BoondReviewQueue(gateway, settings.texts)
        validator_ref = boond("resource", validator) if validator else None
        catalog = access.catalog.value
        sources = Sources(gateway, reader, store)
        if not request.dry_run:
            # Decisions taken in Boond since the last run, in the order of the two validations.
            steps["decisions"] = counts(await sync_decisions(store, queue))
            relay = Relay(
                store,
                queue,
                assistant,
                validator_ref,
                after_write=report_in_boond(queue, reader, catalog, validator_ref, store),
                follow_up=follow_ups(reader, catalog),
            )
            steps["confirmations"] = counts(
                await sync_confirmations(relay, target_of=targets(reader))
            )
            now = datetime.now(UTC)
            steps["ace_writes"] = counts(
                await request_ace_writes(relay, reader, catalog, now.date(), settings.solution)
            )
            steps["pipeline_writes"] = counts(
                await request_pipeline_writes(relay, reader, catalog, settings.boond_states, now)
            )
            steps["lead_writes"] = counts(
                await write_validated_leads(store, queue, reader, validator_ref)
            )
            steps["invitations"] = counts(
                await notify_invitations(sources, queue, settings, validator_ref)
            )
            if request.mode is Mode.SYNC and settings.prospect_states:
                writer = ProspectWriter(selling_client(access, aws), catalog)
                desk = ProspectDesk(sources, queue, writer)
                synced, tracked = await follow_prospects(desk, settings)
                steps["prospects"], steps["enrichment"] = counts(synced), counts(tracked)
        proposals = Proposals(
            store,
            dry_run=request.dry_run,
            queue=queue,
            validator=validator_ref,
            catalog=catalog,
            solution=settings.solution,
        )
        maps = AccountMaps(sources, settings, record=not request.dry_run)
        toolbox = Toolbox(gateway, gateway_tools, reader, proposals, maps, assistant, settings)
        conversation = await converse(
            request, claude, toolbox.tools(request.mode), proposals, system=toolbox.system
        )
    return conversation, steps


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run the example agent once.",
        epilog="Environment: " + "; ".join(f"{k}: {v}" for k, v in ENVIRONMENT.items()),
    )
    parser.add_argument("mode", choices=sorted(MODES))
    parser.add_argument(
        "--write", action="store_true", help="carry over decisions and post proposals in Boond"
    )
    parser.add_argument(
        "--limit", type=int, default=20, help="most items Claude reads from each source"
    )
    parser.add_argument("--question", help="question asked in conversation mode")
    args = parser.parse_args()
    mode = MODES[args.mode]
    if mode is Mode.CHAT and not args.question:
        parser.error("conversation needs --question")
    request = Request(mode, dry_run=not args.write, limit=args.limit, question=args.question)
    conversation, steps = asyncio.run(run(request))
    print(conversation.text)
    summary = {
        "stop_reason": conversation.stop_reason,
        "dry_run": conversation.dry_run,
        "proposals": len(conversation.proposals),
        "tool_calls": conversation.tool_calls,
        "usage": conversation.usage,
        **steps,
    }
    print(json.dumps(summary, indent=2), file=sys.stderr)


if __name__ == "__main__":
    main()
