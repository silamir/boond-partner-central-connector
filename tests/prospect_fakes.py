"""Fake Selling API for prospects: what is created is read back by the next run."""

from collections.abc import Sequence
from typing import Any

from botocore.exceptions import ClientError
from lead_fakes import MODIFIED, FakeLeadReader


class ProspectApi(FakeLeadReader):
    """Reader and Selling client in one: ``CreateEngagement`` is idempotent, like the real one."""

    catalog = "Sandbox"

    def __init__(self, *leads: dict[str, Any], opportunities: Sequence[dict[str, Any]] = ()):
        super().__init__(*leads)
        self.requests: list[dict[str, Any]] = []
        self.by_token: dict[str, str] = {}
        self.error: str | None = None
        self.tasks: list[dict[str, Any]] = []
        self.statuses: dict[str, tuple[str, str]] = {}
        """Status and reason by prospect, for the enrichments asked."""
        self.opportunities = list(opportunities)

    def create_engagement(self, **request: Any) -> dict[str, str]:
        if self.error is not None:
            raise ClientError({"Error": {"Code": self.error, "Message": "non"}}, "CreateEngagement")
        self.requests.append(request)
        token = request["ClientToken"]
        if token not in self.by_token:
            ident = self.by_token[token] = f"eng-new{len(self.by_token) + 1}"
            self.leads[ident] = {
                "Id": ident,
                "Title": request["Title"],
                "ModifiedAt": MODIFIED,
                "Contexts": request["Contexts"],
            }
        return {"Id": self.by_token[token]}

    def start_prospecting_from_engagement_task(self, **request: Any) -> dict[str, str]:
        self.tasks.append(request)
        return {"TaskId": f"task-{len(self.tasks)}"}

    def get_prospecting_status(self, task: str, lead: str) -> tuple[str, str]:
        return self.statuses.get(lead, ("PENDING", ""))

    def list_opportunities(self) -> list[dict[str, Any]]:
        return self.opportunities

    def list_customer_accounts(self) -> list[dict[str, Any]]:
        return []

    def answer(self, ident: str, result: dict[str, Any]) -> None:
        """AWS enriches the prospect ``ident``."""
        kept = [c for c in self.leads[ident]["Contexts"] if c["Type"] == "Lead"]
        found = {"Type": "ProspectingResult", "Payload": {"ProspectingResult": result}}
        self.leads[ident]["Contexts"] = [*kept, found]
