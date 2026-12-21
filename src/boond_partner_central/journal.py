"""Journal structuré de l'agent (INFRA-06).

Une ligne JSON par événement sur la sortie standard, qu'AgentCore Runtime
envoie dans CloudWatch Logs. Comme la table, le journal ne contient que des
identifiants, des codes, des états et des compteurs : aucune donnée client,
aucun message d'erreur libre.

Chaque ligne porte l'identifiant du run (``run_id``, la session AgentCore
quand il y en a une) : un run se suit de bout en bout en filtrant sur lui.
Les événements :

- ``run.started``, ``run.finished`` et ``run.failed`` : un run et ses compteurs ;
- ``proposal.proposed``, ``proposal.review_posted`` : la proposition, puis
    l'action Boond où le commercial décide ;
- ``proposal.validated``, ``proposal.refused`` : la décision, avec son auteur
    (``by``, l'action Boond qui porte le flag) ;
- ``proposal.confirming``, ``proposal.written``, ``proposal.error`` : la
    confirmation demandée à Partner Central, l'écriture et ses échecs ;
- ``digest.sent``, ``digest.skipped``, ``digest.failed`` : l'e-mail de la
    synthèse du lundi (identifiant SES et nombre de destinataires, jamais les
    adresses ni le texte) ;
- ``desktop.listed``, ``desktop.decided``, ``desktop.rejected``,
    ``desktop.failed`` : les outils de Claude Desktop (DESK-01). Une décision
    porte l'identifiant Cognito de la personne (``user``), jamais son adresse.

``run.failed``, ``proposal.error``, ``digest.failed``, ``account_map.failed``
et ``desktop.failed`` sont de niveau
``ERROR`` : une alarme CloudWatch les compte (stack
``boond_partner_central-<stage>-agent-runtime``).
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
    {"run.failed", "proposal.error", "digest.failed", "account_map.failed", "desktop.failed"}
)
"""Événements de niveau ``ERROR``, comptés par l'alarme."""

_logger = logging.getLogger(LOGGER_NAME)
_run_id: ContextVar[str | None] = ContextVar("boond_partner_central_run_id", default=None)


class JsonFormatter(logging.Formatter):
    """Une ligne JSON : heure, niveau, run, puis les champs de l'événement."""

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
    """Handler posé par ``configure``, reconnu pour ne pas le poser deux fois."""


def configure(stream: IO[str] | None = None) -> None:
    """Écrit le journal en JSON sur ``stream`` (la sortie standard), une seule fois."""
    logger = logging.getLogger("boond_partner_central")
    if any(isinstance(handler, _JournalHandler) for handler in logger.handlers):
        return
    handler = _JournalHandler(stream or sys.stdout)
    handler.setFormatter(JsonFormatter())
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


def start_run(run_id: str | None = None) -> str:
    """Identifiant du run en cours, repris sur chaque ligne du journal."""
    current = run_id or uuid.uuid4().hex
    _run_id.set(current)
    return current


def record(event: str, **fields: Any) -> None:
    """Note ``event`` ; les champs à ``None`` sont omis."""
    level = logging.ERROR if event in ERROR_EVENTS else logging.INFO
    _logger.log(level, event, extra={"fields": {"event": event, **fields}})
