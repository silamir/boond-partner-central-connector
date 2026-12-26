"""AWS invitations reported once in Boond, with no write to Partner Central."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

import pytest
from anthropic.lib.tools import ToolError
from boond_fakes import FakeBoond
from botocore.exceptions import ClientError
from partner import DEMO_SETTINGS, SETTINGS

from boond_partner_central.account_sources import Sources
from boond_partner_central.agent.invitation_tools import invitation_tools
from boond_partner_central.invitations import (
    Invitation,
    InvitationNotes,
    InvitationNotices,
    notify_invitations,
)
from boond_partner_central.mappings import MappingStore, Ref, boond, partner_central
from boond_partner_central.review_queue import BoondReviewQueue

if TYPE_CHECKING:
    from types_boto3_dynamodb.service_resource import Table

VALIDATOR = boond("resource", 1)
EXPIRES = "2027-01-12T10:00:00+00:00"


def invitation(
    ident: str = "engi-1",
    *,
    company: str = "Altiplano Énergie",
    website: str = "https://www.altiplano-energie.example",
    title: str = "Migration vers Amazon Redshift",
    expires: str = EXPIRES,
) -> dict[str, Any]:
    return {
        "Id": ident,
        "PayloadType": "OpportunityInvitation",
        "EngagementTitle": "Engagement",
        "SenderCompanyName": "AWS",
        "ExpirationDate": expires,
        "Payload": {
            "OpportunityInvitation": {
                "Customer": {"CompanyName": company, "WebsiteUrl": website, "CountryCode": "FR"},
                "Project": {"Title": title, "BusinessProblem": "Entrepôt <saturé>."},
            }
        },
    }


class Reader:
    """Partner Central limited to reads: any write would be an ``AttributeError``."""

    def __init__(self, *invitations: dict[str, Any]) -> None:
        self.invitations = {item["Id"]: item for item in invitations}

    def list_pending_invitations(self) -> list[dict[str, Any]]:
        keys = ("Id", "PayloadType", "ExpirationDate")
        return [{key: item[key] for key in keys} for item in self.invitations.values()]

    def get_invitation(self, identifier: str) -> dict[str, Any]:
        return self.invitations[identifier]


@pytest.fixture
def api() -> FakeBoond:
    fake = FakeBoond()
    site = "https://www.altiplano-energie.example"
    fake.company(7540, name="Altiplano Énergie", website=site, flags=[3])
    fake.open_opportunity(2986, "Migration vers Redshift", "aws", company=7540, flags=(3,))
    fake.open_opportunity(2989, "Refonte de l'intranet", company=7540, flags=(3,))
    return fake


def notify(
    api: FakeBoond,
    table: "Table",
    reader: Reader,
    validator: Ref | None = VALIDATOR,
    settings: Any = DEMO_SETTINGS,
) -> InvitationNotes:
    sources = Sources(api, cast(Any, reader), MappingStore(table))
    return asyncio.run(notify_invitations(sources, BoondReviewQueue(api), settings, validator))


def test_an_invitation_is_noted_once_on_the_closest_opportunity(
    api: FakeBoond, table: "Table"
) -> None:
    reader = Reader(invitation())
    notes = notify(api, table, reader)
    assert notes == InvitationNotes(pending=1, noted=["pc#invitation#engi-1"])
    ((ident, action),) = api.actions.items()
    assert action["flags"] == set()  # information: nothing to decide in Boond
    assert action["arguments"]["opportunityId"] == "2986"
    text = action["arguments"]["text"]
    assert "invitation à accepter avant le 12/01/2027" in text
    assert "Entrepôt &lt;saturé&gt;." in text
    notice = InvitationNotices(table).all()[partner_central("invitation", "engi-1")]
    assert notice.opportunity == boond("opportunity", 2986)
    assert (notice.action, notice.expires) == (boond("action", ident), EXPIRES)
    (item,) = table.scan()["Items"]
    assert "Altiplano" not in str(item)  # identifiers only

    api.calls.clear()
    assert notify(api, table, reader) == InvitationNotes(pending=1)
    assert api.calls == []


def test_without_a_close_opportunity_the_company_contact_gets_the_note(
    api: FakeBoond, table: "Table"
) -> None:
    notify(api, table, Reader(invitation(title="Supervision des parcs éoliens")))
    (action,) = api.actions.values()
    assert action["arguments"]["contactId"] == "2999"
    assert action["arguments"]["companyId"] == "7540"


@pytest.mark.parametrize("company", ["Inconnue SAS", ""])
def test_an_unknown_customer_goes_to_the_validator(
    api: FakeBoond, table: "Table", company: str
) -> None:
    found = notify(api, table, Reader(invitation(company=company, website="")))
    assert found.unmatched == 1
    (action,) = api.actions.values()
    assert action["arguments"]["resourceId"] == "1"


def test_without_a_scope_flag_the_customer_is_searched_for_in_all_of_boond(
    api: FakeBoond, table: "Table"
) -> None:
    notify(api, table, Reader(invitation()), settings=SETTINGS)
    (action,) = api.actions.values()
    assert action["arguments"]["opportunityId"] == "2986"


def test_a_note_refused_by_boond_is_tried_again(api: FakeBoond, table: "Table") -> None:
    reader = Reader(invitation())
    api.errors["boond_actions_create"] = "BoondManager API 503"
    assert notify(api, table, reader).failed == ["pc#invitation#engi-1"]
    assert InvitationNotices(table).all() == {}
    api.errors.clear()
    assert notify(api, table, reader).noted == ["pc#invitation#engi-1"]


def test_nobody_to_tell_is_a_failure(api: FakeBoond, table: "Table") -> None:
    reader = Reader(invitation(company="Inconnue SAS", website=""))
    assert notify(api, table, reader, validator=None).failed == ["pc#invitation#engi-1"]


def test_an_invitation_being_reported_by_another_run_is_left_to_it(
    api: FakeBoond, table: "Table"
) -> None:
    ref = partner_central("invitation", "engi-1")
    assert InvitationNotices(table).claim(ref)
    assert notify(api, table, Reader(invitation())) == InvitationNotes(pending=1)
    assert api.actions == {}
    later = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    assert InvitationNotices(table, clock=lambda: later).claim(ref)  # interrupted run


def test_a_lead_invitation_has_no_project() -> None:
    found = Invitation.from_payload(
        {
            "Id": "engi-2",
            "PayloadType": "LeadInvitation",
            "EngagementTitle": "Lead Brisach",
            "EngagementDescription": "x" * 600,
            "Payload": {"LeadInvitation": {"Customer": {"CompanyName": "Brisach Santé"}}},
        }
    )
    assert (found.kind_label, found.title) == ("lead", "Lead Brisach")
    assert len(found.details) == 500 and found.details.endswith("…")
    assert found.deadline == "date d'expiration inconnue"
    assert found.lines(None, None)[0] == "Co-sell AWS · invitation à accepter"


def test_the_tool_lists_what_expires_first(api: FakeBoond, table: "Table") -> None:
    late = invitation("engi-2", company="Inconnue SAS", website="", expires="2027-01-30T10:00:00")
    reader = Reader(late, invitation())
    notify(api, table, reader)
    (tool,) = invitation_tools(cast(Any, reader), MappingStore(table))
    found = json.loads(asyncio.run(cast(Any, tool.call({}))))
    assert found["total"] == 2
    first, second = found["invitations"]
    assert first == {
        "invitation": "pc#invitation#engi-1",
        "kind": "opportunité",
        "customer": "Altiplano Énergie",
        "title": "Migration vers Amazon Redshift",
        "expires": "2027-01-12",
        "boond_company": "boond#company#7540",
        "boond_opportunity": "boond#opportunity#2986",
    }
    assert second["boond_company"] is None


def test_an_unreadable_catalog_is_a_tool_error(table: "Table") -> None:
    class Broken(Reader):
        def list_pending_invitations(self) -> list[dict[str, Any]]:
            raise ClientError({"Error": {"Code": "Throttled", "Message": "lent"}}, "List")

    (tool,) = invitation_tools(cast(Any, Broken()), MappingStore(table))
    with pytest.raises(ToolError, match="invitations impossible"):
        asyncio.run(cast(Any, tool.call({})))
