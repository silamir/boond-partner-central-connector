"""Create in Boond the five flags of the two validations, if they are missing.

Run it once before the first run that writes (``run_agent.py --write``)::

    uv run python examples/create_review_flags.py

The flags "ACE à valider", "ACE validé", "ACE refusé" (first validation) and
"ACE à confirmer", "ACE confirmé" (second validation) are created through the Boond
Gateway (``BOOND_GATEWAY_URL``, ``AWS_REGION``). A flag that already exists is left
as it is.
"""

import asyncio
import os
import sys

import boto3

from boond_partner_central.agent.boond_gateway import boond_gateway, list_all_tools
from boond_partner_central.review_queue import BoondReviewQueue


async def create_flags(gateway_url: str, region: str) -> list[str]:
    """Create the missing flags; return their names."""
    aws = boto3.Session(region_name=region)
    async with boond_gateway(gateway_url, aws, region) as gateway:
        await list_all_tools(gateway)
        return await BoondReviewQueue(gateway).create_missing_flags()


def main() -> None:
    gateway_url = os.environ.get("BOOND_GATEWAY_URL")
    if not gateway_url:
        sys.exit("Set BOOND_GATEWAY_URL: MCP URL of the AgentCore Gateway in front of Boond.")
    region = os.environ.get("AWS_REGION") or "us-east-1"
    created = asyncio.run(create_flags(gateway_url, region))
    print("Flags created:", ", ".join(created) if created else "none, they all exist")


if __name__ == "__main__":
    main()
