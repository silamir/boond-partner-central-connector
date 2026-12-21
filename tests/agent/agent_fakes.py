"""Doublures communes aux tests de l'agent."""

from collections.abc import AsyncIterator, Iterable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from anthropic.types.beta import BetaMessage

MODIFIED = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)


def message(stop_reason: str, *blocks: dict[str, Any]) -> BetaMessage:
    return BetaMessage.model_validate(
        {
            "id": "msg",
            "type": "message",
            "role": "assistant",
            "model": "anthropic.claude-opus-5-5",
            "content": list(blocks),
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
    )


def tool_use(name: str) -> dict[str, Any]:
    return {"type": "tool_use", "id": f"call-{name}", "name": name, "input": {}}


def text(value: str) -> dict[str, Any]:
    return {"type": "text", "text": value}


class FakeRunner:
    def __init__(self, messages: Iterable[BetaMessage]) -> None:
        self._messages = list(messages)

    def __aiter__(self) -> AsyncIterator[BetaMessage]:
        return self._iterate()

    async def _iterate(self) -> AsyncIterator[BetaMessage]:
        for item in self._messages:
            yield item


class FakeClaude:
    """Client Claude dont le tool runner rejoue des messages préparés."""

    def __init__(self, *messages: BetaMessage) -> None:
        self.requests: list[dict[str, Any]] = []
        self._messages = messages
        self.beta = SimpleNamespace(messages=SimpleNamespace(tool_runner=self._tool_runner))

    def _tool_runner(self, **request: Any) -> FakeRunner:
        self.requests.append(request)
        return FakeRunner(self._messages)


class FakeReader:
    """``PartnerCentralReader`` qui note ses appels."""

    catalog = "Sandbox"

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    def list_opportunities(
        self, stages: list[str] | None = None, limit: int | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append(("list_opportunities", stages, limit))
        return [{"Id": "O1", "LastModifiedDate": MODIFIED}]

    def get_opportunity(self, identifier: str) -> dict[str, Any]:
        self.calls.append(("get_opportunity", identifier))
        return {"Id": identifier}

    def get_aws_opportunity_summary(self, identifier: str) -> dict[str, Any]:
        self.calls.append(("get_aws_opportunity_summary", identifier))
        return {"RelatedOpportunityId": identifier}

    def list_leads(self, limit: int | None = None) -> list[dict[str, Any]]:
        self.calls.append(("list_leads", limit))
        return [{"Id": "eng-1"}]

    def get_lead(self, identifier: str) -> dict[str, Any]:
        self.calls.append(("get_lead", identifier))
        return {"Id": identifier}
