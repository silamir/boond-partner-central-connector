"""The example template stays in step with the code (``docs/deploy.md``)."""

import json
from pathlib import Path
from typing import Any

from boond_partner_central import mappings
from boond_partner_central.agent.boond_gateway import TOOL_PREFIX
from boond_partner_central.agent.loop import CLAUDE_FALLBACK_MODEL, CLAUDE_MODEL

TEMPLATE = Path(__file__).parent.parent / "examples" / "infrastructure.json"


def resource(name: str) -> dict[str, Any]:
    found: dict[str, Any] = json.loads(TEMPLATE.read_text())["Resources"][name]["Properties"]
    return found


def keys(schema: list[dict[str, str]]) -> list[str]:
    return [key["AttributeName"] for key in schema]


def test_the_table_has_the_keys_and_indexes_of_the_code() -> None:
    table = resource("Mappings")
    assert keys(table["KeySchema"]) == [mappings.PARTITION_KEY, mappings.SORT_KEY]
    indexes = {i["IndexName"]: keys(i["KeySchema"]) for i in table["GlobalSecondaryIndexes"]}
    assert indexes == {
        mappings.BY_PARTNER_CENTRAL_INDEX: [mappings.SORT_KEY, mappings.PARTITION_KEY],
        mappings.BY_STATE_INDEX: [mappings.STATE_ATTRIBUTE, mappings.UPDATED_AT_ATTRIBUTE],
    }


def test_the_gateway_target_and_the_models_are_those_the_agent_calls() -> None:
    assert f"{resource('BoondTarget')['Name']}___" == TOOL_PREFIX
    claude = resource("AgentPolicy")["PolicyDocument"]["Statement"][0]
    models = claude["Condition"]["StringEquals"]["bedrock-mantle:Model"]
    assert models == [CLAUDE_MODEL, CLAUDE_FALLBACK_MODEL]
