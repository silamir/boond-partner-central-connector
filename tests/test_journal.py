"""Journal structuré : une ligne JSON par événement, sans donnée client (INFRA-06)."""

import io
import json
import logging

import pytest

from boond_partner_central import journal
from boond_partner_central.mappings import Action, MappingStore, Subject, boond, partner_central

SUBJECT = Subject(boond("opportunity", 7), Action.OPPORTUNITY_TO_ACE)


def lines(stream: io.StringIO) -> list[dict[str, object]]:
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def test_events_are_json_lines_with_the_run_id() -> None:
    stream = io.StringIO()
    journal.configure(stream)
    journal.configure(io.StringIO())  # une seule fois : le second appel ne change rien
    assert journal.start_run("session-1") == "session-1"

    journal.record("proposal.validated", subject="boond#opportunity#7", by="boond:action:9")
    journal.record("proposal.error", subject="boond#opportunity#7", error_code="lead_not_found")
    journal.record("run.finished", target=None)
    logging.getLogger("boond_partner_central.autre").info("texte libre %s", 3)

    first, error, finished, other = lines(stream)
    assert first["level"] == "INFO" and first["run_id"] == "session-1"
    assert first["event"] == "proposal.validated" and first["by"] == "boond:action:9"
    assert error["level"] == "ERROR" and error["error_code"] == "lead_not_found"
    assert "target" not in finished
    assert other["message"] == "texte libre 3" and "event" not in other
    assert str(first["time"]).endswith("+00:00")


def test_a_run_without_session_gets_its_own_id() -> None:
    first, second = journal.start_run(), journal.start_run()
    assert first != second and len(first) == 32


def test_the_store_journals_each_step_with_its_author(
    table: object, caplog: pytest.LogCaptureFixture
) -> None:
    store = MappingStore(table, clock=lambda: "2026-12-18T10:00:00+00:00")  # type: ignore[arg-type]
    caplog.set_level(logging.INFO, logger=journal.LOGGER_NAME)
    target = partner_central("opportunity", "O1")

    store.propose(SUBJECT, "v1", score=0.9, target=target)
    store.attach_review(SUBJECT, "v1", boond("action", 9))
    store.validate(SUBJECT, "v1", "boond:action:9")
    store.mark_written(SUBJECT, "v1", target)
    other = Subject(boond("opportunity", 8), Action.OPPORTUNITY_TO_ACE)
    store.propose(other, "v1")
    store.validate(other, "v1", "boond:action:10")
    store.mark_error(other, "v1", "draft_incomplete")

    events = [(r.levelname, r.fields) for r in caplog.records]  # type: ignore[attr-defined]
    common = {"subject": "boond#opportunity#7", "action": "opportunity_to_ace", "version": "v1"}
    assert events[:4] == [
        ("INFO", {"event": "proposal.proposed", **common, "target": target.key, "score": 0.9}),
        ("INFO", {"event": "proposal.review_posted", **common, "review": "boond#action#9"}),
        (
            "INFO",
            {"event": "proposal.validated", **common, "by": "boond:action:9", "error_code": None},
        ),
        ("INFO", {"event": "proposal.written", **common, "target": target.key}),
    ]
    level, error = events[-1]
    assert level == "ERROR"
    assert error["event"] == "proposal.error" and error["error_code"] == "draft_incomplete"
