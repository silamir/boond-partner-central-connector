from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any, cast

import boto3
import pytest
from botocore.stub import Stubber
from partner import PRODUCTION

from boond_partner_central import partner_central_reader
from boond_partner_central.partner_central import Catalog
from boond_partner_central.partner_central_reader import PartnerCentralReader, plain

MODIFIED = datetime(2026, 12, 17, 9, 30, tzinfo=UTC)
SANDBOX = Catalog.SANDBOX.value


def fake_session() -> boto3.Session:
    return boto3.Session(
        aws_access_key_id="AKIDEXAMPLE000000000",
        aws_secret_access_key="secret",
        region_name="us-east-1",
    )


@pytest.fixture
def clients() -> Iterator[tuple[PartnerCentralReader, Stubber, Stubber]]:
    session = fake_session()
    selling = session.client("partnercentral-selling")
    benefits = session.client("partnercentral-benefits")
    with Stubber(selling) as s_stub, Stubber(benefits) as b_stub:
        yield PartnerCentralReader(selling, benefits, Catalog.SANDBOX), s_stub, b_stub
        s_stub.assert_no_pending_responses()
        b_stub.assert_no_pending_responses()


def summary(ident: str) -> dict[str, Any]:
    return {"Catalog": SANDBOX, "Id": ident, "LastModifiedDate": MODIFIED}


SORT = {"SortBy": "LastModifiedDate", "SortOrder": "DESCENDING"}


def test_plain_converts_dates_and_drops_http_metadata() -> None:
    value = {"A": [MODIFIED, {"B": 1}], "ResponseMetadata": {"HTTPStatusCode": 200}}
    assert plain(value) == {"A": ["2026-12-17T09:30:00+00:00", {"B": 1}]}


def test_list_opportunities_follows_every_page(
    clients: tuple[PartnerCentralReader, Stubber, Stubber],
) -> None:
    reader, selling, _ = clients
    selling.add_response(
        "list_opportunities",
        {"OpportunitySummaries": [summary("O1")], "NextToken": "t1"},
        {"Catalog": SANDBOX, "Sort": SORT},
    )
    selling.add_response(
        "list_opportunities",
        {"OpportunitySummaries": [summary("O2")]},
        {"Catalog": SANDBOX, "Sort": SORT, "NextToken": "t1"},
    )

    result = reader.list_opportunities()

    assert [o["Id"] for o in result] == ["O1", "O2"]
    assert result[0]["LastModifiedDate"] == "2026-12-17T09:30:00+00:00"


def test_list_opportunities_filters_by_stage_and_stops_at_limit(
    clients: tuple[PartnerCentralReader, Stubber, Stubber],
) -> None:
    reader, selling, _ = clients
    selling.add_response(
        "list_opportunities",
        {"OpportunitySummaries": [summary("O1"), summary("O2")], "NextToken": "t1"},
        {"Catalog": SANDBOX, "Sort": SORT, "LifeCycleStage": ["Qualified"]},
    )

    result = reader.list_opportunities(life_cycle_stages=["Qualified"], limit=1)

    assert [o["Id"] for o in result] == ["O1"]


def test_the_reader_names_its_catalog(
    clients: tuple[PartnerCentralReader, Stubber, Stubber],
) -> None:
    assert clients[0].catalog == "Sandbox"


def test_limit_must_be_positive(clients: tuple[PartnerCentralReader, Stubber, Stubber]) -> None:
    reader, _, _ = clients
    with pytest.raises(ValueError, match="limit"):
        reader.list_leads(limit=0)


def test_opportunity_details_use_the_stage_catalog(
    clients: tuple[PartnerCentralReader, Stubber, Stubber],
) -> None:
    reader, selling, _ = clients
    selling.add_response(
        "get_opportunity",
        {
            "Catalog": SANDBOX,
            "Id": "O1",
            "LastModifiedDate": MODIFIED,
            "CreatedDate": MODIFIED,
            "RelatedEntityIdentifiers": {},
            "ResponseMetadata": {"HTTPStatusCode": 200},
        },
        {"Catalog": SANDBOX, "Identifier": "O1"},
    )
    selling.add_response(
        "get_aws_opportunity_summary",
        {"Catalog": SANDBOX, "RelatedOpportunityId": "O1", "InvolvementType": "Co-Sell"},
        {"Catalog": SANDBOX, "RelatedOpportunityIdentifier": "O1"},
    )

    detail = reader.get_opportunity("O1")
    aws_view = reader.get_aws_opportunity_summary("O1")

    assert detail["CreatedDate"] == "2026-12-17T09:30:00+00:00"
    assert "ResponseMetadata" not in detail
    assert aws_view["InvolvementType"] == "Co-Sell"


def test_leads_are_engagements_with_a_lead_context(
    clients: tuple[PartnerCentralReader, Stubber, Stubber],
) -> None:
    reader, selling, _ = clients
    selling.add_response(
        "list_engagements",
        {"EngagementSummaryList": [{"Id": "eng-1", "ContextTypes": ["Lead"]}]},
        {"Catalog": SANDBOX, "ContextTypes": ["Lead"]},
    )
    selling.add_response(
        "get_engagement",
        {
            "Id": "eng-1",
            "ModifiedAt": MODIFIED,
            "Contexts": [{"Id": "c1", "Type": "Lead"}],
        },
        {"Catalog": SANDBOX, "Identifier": "eng-1"},
    )

    assert [lead["Id"] for lead in reader.list_leads()] == ["eng-1"]
    lead = reader.get_lead("eng-1")
    assert lead["ModifiedAt"] == "2026-12-17T09:30:00+00:00"
    assert lead["Contexts"][0]["Type"] == "Lead"


def test_aws_lead_invitations_are_pending_lead_invitations_received(
    clients: tuple[PartnerCentralReader, Stubber, Stubber],
) -> None:
    reader, selling, _ = clients
    selling.add_response(
        "list_engagement_invitations",
        {
            "EngagementInvitationSummaries": [
                {"Catalog": SANDBOX, "Id": "engi-1", "PayloadType": "LeadInvitation"}
            ]
        },
        {
            "Catalog": SANDBOX,
            "ParticipantType": "RECEIVER",
            "PayloadType": ["LeadInvitation"],
            "Status": ["PENDING"],
        },
    )

    assert [invitation["Id"] for invitation in reader.list_lead_invitations()] == ["engi-1"]


def test_pending_invitations_are_of_every_kind_and_read_one_by_one(
    clients: tuple[PartnerCentralReader, Stubber, Stubber],
) -> None:
    reader, selling, _ = clients
    selling.add_response(
        "list_engagement_invitations",
        {"EngagementInvitationSummaries": [{"Catalog": SANDBOX, "Id": "engi-1"}]},
        {"Catalog": SANDBOX, "ParticipantType": "RECEIVER", "Status": ["PENDING"]},
    )
    selling.add_response(
        "get_engagement_invitation",
        {"Catalog": SANDBOX, "Id": "engi-1", "ExpirationDate": MODIFIED},
        {"Catalog": SANDBOX, "Identifier": "engi-1"},
    )

    assert [found["Id"] for found in reader.list_pending_invitations()] == ["engi-1"]
    assert reader.get_invitation("engi-1")["ExpirationDate"] == "2026-12-17T09:30:00+00:00"


def test_benefits_are_read_from_the_benefits_api(
    clients: tuple[PartnerCentralReader, Stubber, Stubber],
) -> None:
    reader, _, benefits = clients
    benefits.add_response(
        "list_benefit_applications",
        {"BenefitApplicationSummaries": [{"Id": "ba-1", "UpdatedAt": MODIFIED}]},
        {"Catalog": SANDBOX},
    )
    benefits.add_response(
        "list_benefits",
        {"BenefitSummaries": [{"Id": "b-1", "Name": "MAP"}]},
        {"Catalog": SANDBOX},
    )

    assert reader.list_benefit_applications() == [
        {"Id": "ba-1", "UpdatedAt": "2026-12-17T09:30:00+00:00"}
    ]
    assert reader.list_benefits() == [{"Id": "b-1", "Name": "MAP"}]


def test_for_stage_uses_the_partner_central_role_and_adaptive_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    used: list[object] = []

    def session(config: Any, base: Any = None) -> boto3.Session:
        used.append(config)
        return fake_session()

    monkeypatch.setattr(partner_central_reader, "partner_central_session", session)
    reader = PartnerCentralReader.for_stage(PRODUCTION)

    assert used == [PRODUCTION]
    assert reader._catalog == "AWS"
    for client in (reader._selling, reader._benefits):
        assert cast(Any, client.meta.config).retries["mode"] == "adaptive"
        assert client.meta.region_name == "us-east-1"


ARN_PREFIX = "arn:aws:partnercentral:us-east-1:111111111111:catalog/Sandbox/customer-account/"
ACCOUNT_SORT = {"SortBy": "LAST_MODIFIED_DATE", "SortOrder": "ASCENDING"}


def account_summary(ident: str) -> dict[str, Any]:
    return {
        "Arn": f"{ARN_PREFIX}{ident}",
        "Id": ident,
        "Catalog": SANDBOX,
        "EnrichmentStatus": "ENRICHED",
        "CreatedDate": MODIFIED,
        "LastModifiedDate": MODIFIED,
        "CustomerAccount": {"CompanyName": "Fictive SAS"},
    }


def test_list_customer_accounts_reads_every_page_oldest_change_first(
    clients: tuple[PartnerCentralReader, Stubber, Stubber],
) -> None:
    reader, selling, _ = clients
    selling.add_response(
        "search_customer_accounts",
        {"CustomerAccountSummaries": [account_summary("cust-acc-1")], "NextToken": "t1"},
        {"Catalog": SANDBOX, "Sort": ACCOUNT_SORT, "MaxResults": 100},
    )
    selling.add_response(
        "search_customer_accounts",
        {"CustomerAccountSummaries": [account_summary("cust-acc-2")]},
        {"Catalog": SANDBOX, "Sort": ACCOUNT_SORT, "MaxResults": 100, "NextToken": "t1"},
    )

    result = reader.list_customer_accounts()

    assert [a["Id"] for a in result] == ["cust-acc-1", "cust-acc-2"]
    assert result[0]["LastModifiedDate"] == "2026-12-17T09:30:00+00:00"


def test_list_customer_accounts_keeps_the_changes_since_a_date(
    clients: tuple[PartnerCentralReader, Stubber, Stubber],
) -> None:
    reader, selling, _ = clients
    since = {"GreaterThanOrEquals": {"Key": "LAST_MODIFIED_DATE", "Value": {"DateValue": MODIFIED}}}
    selling.add_response(
        "search_customer_accounts",
        {"CustomerAccountSummaries": [account_summary("cust-acc-2")]},
        {"Catalog": SANDBOX, "Sort": ACCOUNT_SORT, "MaxResults": 100, "Filter": since},
    )

    result = reader.list_customer_accounts(modified_since="2026-12-17T09:30:00+00:00")

    assert [a["Id"] for a in result] == ["cust-acc-2"]


def test_get_customer_account(clients: tuple[PartnerCentralReader, Stubber, Stubber]) -> None:
    reader, selling, _ = clients
    selling.add_response(
        "get_customer_account",
        {
            **{k: v for k, v in account_summary("cust-acc-1").items() if k != "CustomerAccount"},
            "Account": {"CompanyName": "Fictive SAS"},
        },
        {"Catalog": SANDBOX, "Identifier": "cust-acc-1"},
    )
    assert reader.get_customer_account("cust-acc-1")["Account"] == {"CompanyName": "Fictive SAS"}


@pytest.mark.parametrize(
    ("engagements", "expected"),
    [
        ([], ("PENDING", "")),
        ([("eng-other000000001", "FAILED", {})], ("PENDING", "")),
        ([("eng-lead0000000001", "COMPLETED", {})], ("COMPLETED", "")),
        ([("eng-lead0000000001", "FAILED", {"Message": "inconnue"})], ("FAILED", "inconnue")),
    ],
)
def test_the_status_of_an_enrichment_is_the_one_of_the_lead(
    clients: tuple[PartnerCentralReader, Stubber, Stubber],
    monkeypatch: pytest.MonkeyPatch,
    engagements: list[tuple[str, str, dict[str, str]]],
    expected: tuple[str, str],
) -> None:
    reader = clients[0]
    found = [{"EngagementIdentifier": e, "Status": s} | more for e, s, more in engagements]

    class Selling:
        def get_prospecting_from_engagement_task(self, **request: Any) -> dict[str, Any]:
            assert request == {"Catalog": SANDBOX, "TaskIdentifier": "task-1"}
            return {"Engagements": found}

    monkeypatch.setattr(reader, "_selling", Selling())
    assert reader.get_prospecting_status("task-1", "eng-lead0000000001") == expected
