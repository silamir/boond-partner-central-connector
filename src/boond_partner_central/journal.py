"""Structured run log of the agent.

One JSON line per event on standard output, which AgentCore Runtime sends to CloudWatch
Logs. Like the table, the run log holds only IDs, codes, states and counters: no
customer data, no free-form error message.

Each line carries the run ID (``run_id``, the AgentCore session when there is one):
filtering on it follows a run from end to end. The events:

- ``run.started``, ``run.finished`` and ``run.failed``: a run and its counters;
- ``proposal.proposed``, ``proposal.review_posted``: the proposal, then the Boond action
    where the salesperson decides;
- ``proposal.validated``, ``proposal.refused``: the decision, with its author (``by``,
    the Boond action that carries the flag);
- ``proposal.confirming``, ``proposal.written``, ``proposal.error``: the confirmation
    requested from Partner Central, the write and its failures;
- ``enrichment.noted``, ``enrichment.failed``: a dated note of AWS enrichment posted on a
    Boond company (first enrichment or change, number of changed values), and the runs where
    the enrichment could not be read;
- ``invitation.noted``, ``invitation.failed``: an AWS invitation reported once in Boond, and
    the runs where the invitations could not be read;
- ``account_push.failed``: a run where the companies to send to Partner Central could not be
    proposed, confirmed or written (the proposals themselves log ``proposal.*``);
- ``prospects.failed``: a run where the Boond leads could not all be linked or created as
    prospects, with the step and the error code;
- ``digest.sent``, ``digest.skipped``, ``digest.failed``: the email of the Monday digest
    (SES ID and number of recipients, never the addresses or the text);
- ``desktop.listed``, ``desktop.decided``, ``desktop.rejected``, ``desktop.failed``: the
    Claude Desktop tools. A decision carries the person's Cognito ID (``user``), never
    their address;
- ``reminder.failed``: decisions left without an answer could not be recalled to the person
    in charge.

``run.failed``, ``proposal.error``, ``digest.failed``, ``account_map.failed``,
``enrichment.failed``, ``invitation.failed``, ``account_push.failed``, ``prospects.failed``,
``desktop.failed`` and ``reminder.failed`` are at ``ERROR`` level: a CloudWatch alarm counts them
(in the agent runtime stack of the deployment).
"""

import json
import logging
import sys
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import IO, Any, Final

LOGGER_NAME: Final = "boond_partner_central.journal"
ERROR_EVENTS: Final = frozenset(
    {
        "run.failed",
        "proposal.error",
        "digest.failed",
        "account_map.failed",
        "enrichment.failed",
        "invitation.failed",
        "account_push.failed",
        "prospects.failed",
        "desktop.failed",
        "reminder.failed",
    }
)
"""Events at ``ERROR`` level, counted by the alarm."""

_logger = logging.getLogger(LOGGER_NAME)
_run_id: ContextVar[str | None] = ContextVar("boond_partner_central_run_id", default=None)


class JsonFormatter(logging.Formatter):
    """One JSON line: time, level, run, then the fields of the event."""

    def format(self, record: logging.LogRecord) -> str:
        line: dict[str, Any] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "run_id": _run_id.get(),
        }
        line.update(getattr(record, "fields", None) or {"message": record.getMessage()})
        return json.dumps(
            {key: value for key, value in line.items() if value is not None},
            ensure_ascii=False,
            default=str,
        )


class _JournalHandler(logging.StreamHandler):  # type: ignore[type-arg]
    """Handler installed by ``configure``, recognized so that it is not installed twice."""


def configure(stream: IO[str] | None = None) -> None:
    """Write the run log as JSON to ``stream`` (standard output), only once."""
    logger = logging.getLogger("boond_partner_central")
    if any(isinstance(handler, _JournalHandler) for handler in logger.handlers):
        return
    handler = _JournalHandler(stream or sys.stdout)
    handler.setFormatter(JsonFormatter())
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


def start_run(run_id: str | None = None) -> str:
    """ID of the current run, repeated on each line of the run log."""
    current = run_id or uuid.uuid4().hex
    _run_id.set(current)
    return current


def record(event: str, **fields: Any) -> None:
    """Record ``event``; fields set to ``None`` are left out."""
    level = logging.ERROR if event in ERROR_EVENTS else logging.INFO
    _logger.log(level, event, extra={"fields": {"event": event, **fields}})
