"""Records kept in the table by the account map and the invitations: pages and refusals."""

from typing import TYPE_CHECKING, Any, cast

import pytest
from botocore.exceptions import ClientError

from boond_partner_central.account_history import StatusHistory, StatusRecord
from boond_partner_central.invitations import Invitation, InvitationNotices, Match
from boond_partner_central.mappings import boond, partner_central
from boond_partner_central.matching import CompanyFacts

if TYPE_CHECKING:
    from types_boto3_dynamodb.service_resource import Table


class OneByOne:
    """``table`` whose queries return one item per page."""

    def __init__(self, table: "Table") -> None:
        self._table = table

    def query(self, **kwargs: Any) -> Any:
        return self._table.query(**kwargs, Limit=1)


class Refusing:
    """Table whose updates are refused by DynamoDB, for a reason other than the condition."""

    def update_item(self, **_: Any) -> None:
        raise ClientError({"Error": {"Code": "ThrottlingException", "Message": ""}}, "UpdateItem")


def test_every_page_is_read(table: "Table") -> None:
    history, notices = StatusHistory(table), InvitationNotices(table)
    for ident in (1, 2, 3):
        history.save(StatusRecord(boond("company", ident), "to_register", "2027-01-04"), None)
        ref = partner_central("invitation", f"engi-{ident}")
        invitation = Invitation(ref, "LeadInvitation", "", CompanyFacts("", ""), "AWS", "")
        notices.done(invitation, Match(), boond("action", ident))
    paged = cast(Any, OneByOne(table))
    assert len(StatusHistory(paged).all()) == 3
    assert len(InvitationNotices(paged).all()) == 3


def test_other_table_errors_are_not_hidden() -> None:
    refusing = cast(Any, Refusing())
    with pytest.raises(ClientError):
        StatusHistory(refusing).save(StatusRecord(boond("company", 1), "x", "2027-01-04"), None)
    with pytest.raises(ClientError):
        InvitationNotices(refusing).claim(partner_central("invitation", "engi-1"))
