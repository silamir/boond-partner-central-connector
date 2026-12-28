"""Texts and names a partner replaces (``Settings.texts``)."""

import asyncio
from dataclasses import fields, replace
from typing import Any

import pytest
from boond_fakes import FakeBoond

from boond_partner_central.account_batches import AccountPayload, batch_lines
from boond_partner_central.account_push import confirmation_lines
from boond_partner_central.agent.prompts import system_prompt
from boond_partner_central.confirmation import gaps_with
from boond_partner_central.invitations import Invitation
from boond_partner_central.lead_boond import company_arguments, note_lines, plan_lines
from boond_partner_central.leads import Lead
from boond_partner_central.mappings import Action, Subject, boond, partner_central
from boond_partner_central.matching import CompanyFacts
from boond_partner_central.pipeline_write import explain_changes, report_lines
from boond_partner_central.review_queue import (
    Anchor,
    BoondReviewQueue,
    Draft,
    ReviewError,
    Verdict,
    confirmation_text,
    note_text,
)
from boond_partner_central.settings import Settings
from boond_partner_central.texts import DEFAULT_TEXTS, FlagNames, Texts

FLAGS = FlagNames("To review", "Approved", "Refused", "To confirm", "Confirmed")
ENGLISH = Texts(
    agent="Acme Bridge",
    flags=FLAGS,
    note_type="Memo (AWS)",
    decide="Replace {pending} with {validated} or {refused}.",
    batch_decide="One answer for the batch: {validated} or {refused}.",
    batch_confirm="{confirmed} to create them.",
)
OPPORTUNITY = boond("opportunity", 7)
DECLARE = Subject(OPPORTUNITY, Action.OPPORTUNITY_TO_ACE)


def changed(**values: Any) -> Texts:
    return replace(DEFAULT_TEXTS, **values)


def marked() -> Texts:
    """Every template replaced with its name, so that no default can go unnoticed."""
    names = [f.name for f in fields(Texts) if f.name not in {"agent", "flags", "note_type"}]
    return changed(**{name: f"<{name}>" for name in names})


def run(coroutine: Any) -> Any:
    return asyncio.run(coroutine)


def test_the_flags_and_the_note_type_of_the_partner_are_used_in_boond() -> None:
    api = FakeBoond(flags={})
    queue = BoondReviewQueue(api, ENGLISH)
    api.note_type_name = "Memo (AWS)"
    with pytest.raises(ReviewError, match="To review, Approved"):
        run(queue.flags())

    assert run(queue.create_missing_flags()) == list(FLAGS.names)
    action = run(queue.post(Draft(DECLARE, "v1", "Why."), Anchor(OPPORTUNITY)))

    text = api.actions[action.id]["arguments"]["text"]
    assert "Proposition de l'agent Acme Bridge." in text
    assert text.endswith("Replace To review with Approved or Refused.")
    assert api.flags_on(action) == {api.flags["To review"]}
    api.decide(action, "Approved", replacing="To review")
    assert run(queue.verdicts([action])) == {action: Verdict.VALIDATED}


def test_the_agent_s_name_reaches_claude() -> None:
    settings = Settings(partner="Acme", boond_states={}, texts=ENGLISH)
    assert system_prompt(settings).startswith("Tu es Acme Bridge, l'assistant co-sell AWS de Acme")


def test_every_line_of_the_boond_actions_comes_from_the_texts() -> None:
    texts = marked()
    target = partner_central("opportunity", "O1")
    company = boond("company", 3)
    payload = AccountPayload.of(company, CompanyFacts("Acme"), "X-")
    assert payload is not None
    lead = Lead.from_engagement({"Id": "eng-1"})
    invitation = Invitation(
        partner_central("invitation", "engi-1"),
        "LeadInvitation",
        "Title",
        CompanyFacts("Acme"),
        "AWS",
        "2027-01-20",
        "Need",
    )
    explained = explain_changes("O1", {"A": "1"}, {"B": "2"}, texts)
    lines = [
        *note_text(DECLARE, "v1", "<summary>", target, texts).split("<br>"),
        *confirmation_text(DECLARE, "v1", ["<write>"], texts).split("<br>"),
        *batch_lines([payload], "AWS", texts),
        *(line for line in confirmation_lines([payload], "AWS", texts) if line[:2] != "- "),
        *explained({"A": "2"}),
        *explained({"A": "1"}),
        *gaps_with({"A": 1, "B": 1}, texts)({"B": 2, "C": 3}),
        *gaps_with({"A": 1}, texts)({"A": 1}),
        *report_lines("O1", None, texts),
        *plan_lines(lead, None, texts),
        company_arguments(lead, texts)["note"],
        *note_lines(lead, company, texts)[:2],
        *invitation.lines(None, None, texts),
        *invitation.lines(company, None, texts),
        *replace(invitation, expires="").lines(company, OPPORTUNITY, texts),
    ]
    unescaped = [line.replace("&lt;", "<").replace("&gt;", ">") for line in lines if line]
    assert [line for line in unescaped if not line.startswith("<")] == []


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"decide": "See {flag}"}, r"'decide': unknown fields \['flag'\]"),
        ({"batch_failed": "{company.id}"}, r"unknown fields \['company.id'\]"),
        ({"no_change": "{}"}, r"unknown fields \[''\]"),
        ({"agent": " "}, "needs a name"),
        ({"note_type": ""}, "action type"),
    ],
)
def test_a_wrong_text_is_refused_when_the_settings_are_built(
    values: dict[str, str], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        changed(**values)


@pytest.mark.parametrize("name", ["", " A", "A|B", "A\nB", "ACE validé"])
def test_a_flag_boond_could_not_find_is_refused(name: str) -> None:
    with pytest.raises(ValueError, match="flag name"):
        FlagNames(pending=name)


def test_a_boond_value_with_braces_is_written_as_it_is() -> None:
    text = DEFAULT_TEXTS.fill(DEFAULT_TEXTS.batch_failed, company="{agent}", code="{0}")
    assert text == "- Société Boond {agent} : refusée par Partner Central ({0})."
