import pytest

from boond_partner_central.agent.prompts import Changes, Mode, instruction


def test_sync_and_digest_mention_the_limit() -> None:
    assert "au plus 5 éléments" in instruction(Mode.SYNC, 5)
    assert "au plus 7 éléments" in instruction(Mode.DIGEST, 7)


def test_chat_carries_the_question() -> None:
    assert instruction(Mode.CHAT, 5, "Quels leads AWS ?").endswith("Question : Quels leads AWS ?")


def test_chat_needs_a_question() -> None:
    with pytest.raises(ValueError, match="question"):
        instruction(Mode.CHAT, 5)


def test_an_event_run_names_the_changed_objects_only() -> None:
    text = instruction(Mode.EVENT, 20, changes=Changes(("O1", "O2"), ()))
    assert "modifiées : O1, O2." in text
    assert "créés ou modifiés : aucun." in text
    assert "eux seuls" in text


def test_an_event_run_needs_changes() -> None:
    assert not Changes()
    with pytest.raises(ValueError, match="événement"):
        instruction(Mode.EVENT, 20, changes=Changes())


def test_invitations_alone_do_not_need_claude() -> None:
    changes = Changes(invitations=("engi-1",))
    assert changes and not changes.for_claude
    with pytest.raises(ValueError, match="événement"):
        instruction(Mode.EVENT, 20, changes=changes)
