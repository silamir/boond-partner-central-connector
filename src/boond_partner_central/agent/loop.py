"""Boucle de Claude : Claude Opus 5.5 sur Bedrock et les outils du connecteur.

``converse`` laisse le tool runner du SDK Anthropic mener la boucle d'outils
jusqu'à la réponse finale. Si Claude Opus 5.5 refuse une requête, le SDK la
rejoue sur Claude Opus 5 (``BetaRefusalFallbackMiddleware`` : Bedrock n'a pas de
repli côté serveur). ``Toolbox`` assemble les outils de chaque mode.
"""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

import boto3
from anthropic import AsyncAnthropicBedrockMantle, BetaFallbackState, BetaRefusalFallbackMiddleware
from anthropic.lib.tools import BetaAsyncFunctionTool
from anthropic.lib.tools.mcp import async_mcp_tool
from anthropic.types.beta import BetaMessage, BetaMessageParam, BetaOutputConfigParam
from mcp import ClientSession
from mcp.types import Tool

from boond_partner_central.agent.boond_gateway import read_tools
from boond_partner_central.agent.hygiene_tools import hygiene_tools
from boond_partner_central.agent.lead_tools import lead_tools_for
from boond_partner_central.agent.map_tools import AccountMaps, map_tools
from boond_partner_central.agent.partner_central_agent import PartnerCentralAgent
from boond_partner_central.agent.prompts import Changes, Mode, instruction, system_prompt
from boond_partner_central.agent.tools import (
    Proposals,
    assistant_tools,
    candidate_tools,
    mapping_tools,
    partner_central_tools,
)
from boond_partner_central.partner_central_reader import PartnerCentralReader
from boond_partner_central.settings import Settings

CLAUDE_MODEL = "anthropic.claude-opus-5-5"
"""Claude Opus 5.5 sur Amazon Bedrock (point d'accès ``bedrock-mantle``, API Messages)."""

CLAUDE_FALLBACK_MODEL = "anthropic.claude-opus-5"
"""Modèle de repli quand Claude Opus 5.5 refuse une requête (``stop_reason`` ``refusal``)."""

MAX_TOKENS = 16_000
EFFORT: dict[Mode, Literal["medium", "high"]] = {
    Mode.SYNC: "high",
    Mode.DIGEST: "medium",
    Mode.CHAT: "medium",
    Mode.EVENT: "high",
}
"""Effort de Claude par mode ; Opus 5.5 vaut ``medium`` par défaut."""
MAX_ITERATIONS = {Mode.SYNC: 40, Mode.DIGEST: 30, Mode.CHAT: 20, Mode.EVENT: 20}
"""Nombre maximal d'appels au modèle par run."""
USAGE_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)
"""Jetons comptés par run, pour suivre le coût de Claude."""


@dataclass(frozen=True)
class Request:
    mode: Mode
    dry_run: bool = True
    limit: int = 20
    question: str | None = None
    changes: Changes | None = None
    """Objets Partner Central à traiter (mode événement)."""
    model: str = CLAUDE_MODEL
    """Modèle appelé ; ne change que pour évaluer un autre modèle (AGT-06)."""


@dataclass
class Conversation:
    """Ce que Claude a fait et dit pendant un run : texte final, propositions, compteurs."""

    text: str
    stop_reason: str | None
    model: str | None
    dry_run: bool
    proposals: list[dict[str, Any]] = field(default_factory=list)
    tool_calls: dict[str, int] = field(default_factory=dict)
    iterations: int = 0
    usage: dict[str, int] = field(default_factory=dict)
    """Jetons consommés par le run, appels au modèle cumulés (``USAGE_FIELDS``)."""


@dataclass(frozen=True)
class Toolbox:
    """Ce dont les outils de Claude ont besoin : Boond, Partner Central, propositions.

    Les évaluations (AGT-06) montent la même boîte sur un monde simulé.
    """

    gateway: ClientSession
    gateway_tools: list[Tool]
    """Outils de la Gateway Boond ; Claude n'en voit que les lectures."""
    reader: PartnerCentralReader
    proposals: Proposals
    maps: AccountMaps
    assistant: PartnerCentralAgent
    settings: Settings

    @property
    def system(self) -> str:
        """Prompt système du partenaire."""
        return system_prompt(self.settings)

    def tools(self, mode: Mode) -> list[BetaAsyncFunctionTool[Any]]:
        """Outils de Claude pour ``mode`` : lectures Boond, outils de l'agent, agent d'AWS."""
        gateway, reader, proposals = self.gateway, self.reader, self.proposals
        own_tools = [
            *partner_central_tools(reader),
            *candidate_tools(gateway, proposals.store, self.settings.aws_tool),
            *mapping_tools(proposals),
            *lead_tools_for(proposals, reader, gateway),
            *hygiene_tools(reader, proposals.store, gateway, self.settings.boond_states),
            *map_tools(self.maps),
        ]
        if mode is Mode.DIGEST:
            own_tools = [tool for tool in own_tools if not tool.name.startswith("propose")]
        boond_tools = [async_mcp_tool(tool, gateway) for tool in read_tools(self.gateway_tools)]
        return [*boond_tools, *own_tools, *assistant_tools(self.assistant)]


def bedrock_claude(aws: boto3.Session, region: str) -> AsyncAnthropicBedrockMantle:
    """Client Claude sur Bedrock, avec les identifiants de ``aws`` et le repli sur Opus 5."""
    credentials = aws.get_credentials()
    if credentials is None:
        raise RuntimeError("aucun identifiant AWS pour appeler Claude sur Bedrock")
    frozen = credentials.get_frozen_credentials()
    return AsyncAnthropicBedrockMantle(
        aws_region=region,
        aws_access_key=frozen.access_key,
        aws_secret_key=frozen.secret_key,
        aws_session_token=frozen.token,
        middleware=[BetaRefusalFallbackMiddleware([{"model": CLAUDE_FALLBACK_MODEL}])],
    )


async def converse(
    request: Request,
    claude: AsyncAnthropicBedrockMantle,
    tools: Sequence[BetaAsyncFunctionTool[Any]],
    proposals: Proposals,
    system: str,
) -> Conversation:
    """Mène la boucle d'outils jusqu'à la réponse finale de Claude.

    ``system`` est le prompt système (``Toolbox.system``) ; le modèle appelé est
    celui de ``request``.
    """
    question = instruction(request.mode, request.limit, request.question, request.changes)
    messages: list[BetaMessageParam] = [{"role": "user", "content": question}]
    output_config: BetaOutputConfigParam = {"effort": EFFORT[request.mode]}
    runner = claude.beta.messages.tool_runner(
        model=request.model,
        max_tokens=MAX_TOKENS,
        system=system,
        tools=list(tools),
        messages=messages,
        output_config=output_config,
        cache_control={"type": "ephemeral"},
        max_iterations=MAX_ITERATIONS[request.mode],
    )
    calls: Counter[str] = Counter()
    usage: Counter[str] = Counter()
    last: BetaMessage | None = None
    iterations = 0
    with BetaFallbackState():
        async for message in runner:
            iterations += 1
            last = message
            calls.update(block.name for block in message.content if block.type == "tool_use")
            usage.update({name: getattr(message.usage, name) or 0 for name in USAGE_FIELDS})
    if last is None:
        raise RuntimeError("Claude n'a renvoyé aucun message")
    text = "" if last.stop_reason == "refusal" else _text(last)
    return Conversation(
        text=text,
        stop_reason=last.stop_reason,
        model=last.model,
        dry_run=request.dry_run,
        proposals=proposals.recorded,
        tool_calls=dict(calls),
        iterations=iterations,
        usage={name: usage[name] for name in USAGE_FIELDS},
    )


def _text(message: BetaMessage) -> str:
    return "\n".join(block.text for block in message.content if block.type == "text").strip()
