"""Boond leads linked to Partner Central prospects, or created: fictitious companies only."""

import asyncio
import html
from dataclasses import replace
from datetime import date
from typing import TYPE_CHECKING, Any

import pytest
from boond_fakes import FakeBoond
from lead_fakes import engagement, prospecting
from partner import SETTINGS
from prospect_fakes import ProspectApi

from boond_partner_central.account_map import AccountMap, build_account_map
from boond_partner_central.account_sources import Sources
from boond_partner_central.ace_candidates import ace_candidates
from boond_partner_central.leads import unhandled_leads
from boond_partner_central.mappings import (
    Action,
    MappingStore,
    Ref,
    State,
    Subject,
    boond,
    partner_central,
)
from boond_partner_central.prospect_draft import boond_source
from boond_partner_central.prospect_leads import aws_leads, open_in_scope
from boond_partner_central.prospect_sync import (
    ProspectDesk,
    ProspectSync,
    ProspectWriter,
    sync_prospects,
)
from boond_partner_central.prospect_tracking import (
    ProspectTracking,
    follow_prospects,
    track_prospects,
)
from boond_partner_central.review import sync_decisions
from boond_partner_central.review_queue import BoondReviewQueue

if TYPE_CHECKING:
    from types_boto3_dynamodb.service_resource import Table

LEAD, QUALIFIED, LOST = 0, 28, 2
AUTO = replace(SETTINGS, prospect_states=(0, 4, 14, 26), prospects_automatic=True)
OPPORTUNITY = boond("opportunity", 3000)
SUBJECT = Subject(OPPORTUNITY, Action.OPPORTUNITY_TO_LEAD)
RICH = prospecting(MarketplaceEngagementScore="High", programs=["MAP"])


class World:
    """One Boond lead, the prospects AWS knows, and the runs over them."""

    def __init__(self, table: "Table", *leads: dict[str, Any]) -> None:
        self.boond = FakeBoond()
        self.api = ProspectApi(*leads)
        self.store = MappingStore(table)
        self.queue = BoondReviewQueue(self.boond)
        self.sources = Sources(self.boond, self.api, self.store)  # type: ignore[arg-type]
        self.desk = ProspectDesk(
            self.sources,
            self.queue,
            ProspectWriter(self.api, "Sandbox"),  # type: ignore[arg-type]
        )
        self.settings = AUTO

    def lead(
        self,
        ident: int = 3000,
        name: str = "Gypaète Logistique",
        domain: str = "gypaete-logistique.example",
        state: int = LEAD,
        **contact: str,
    ) -> Ref:
        """AWS opportunity of a company, with a full contact unless ``contact`` changes it."""
        company, person = ident + 1000, ident + 2000
        self.boond.company(
            company,
            name=name,
            website=f"https://www.{domain}",
            country="France",
            town="Lyon",
            postcode="69001",
        )
        fields = {
            "firstName": "Lina",
            "lastName": "Fictive",
            "email1": f"Lina.Fictive@{domain}",
            "function": "DSI",
        }
        self.boond.contact(person, company, **(fields | contact))
        found = self.boond.open_opportunity(
            ident, "Entrepôt de données", "aws", company=company, state=state
        )
        self.boond.opportunities[str(ident)] |= {
            "description": "Note interne : budget confidentiel",
            "creationDate": "2026-12-20T09:00:00+0100",
        }
        self.boond.relations[str(ident)]["contact"] = str(person)
        return found

    def sync(self) -> ProspectSync:
        return asyncio.run(self._sync())

    async def _sync(self) -> ProspectSync:
        await sync_decisions(self.store, self.queue)
        opened = await open_in_scope(self.boond, self.settings)
        found = await aws_leads(self.store, opened, self.settings)
        return await sync_prospects(self.desk, self.settings, found)

    def track(self, new: frozenset[Ref] = frozenset()) -> ProspectTracking:
        return asyncio.run(self._track(new))

    async def _track(self, new: frozenset[Ref]) -> ProspectTracking:
        opened = await open_in_scope(self.boond, self.settings)
        found = await aws_leads(self.store, opened, self.settings)
        return await track_prospects(self.desk, self.settings, found, new)

    def account_map(self) -> AccountMap:
        return asyncio.run(
            build_account_map(self.sources, settings=self.settings, today=date(2026, 12, 29))
        )

    def candidates(self) -> list[Any]:
        states = self.settings.prospect_states
        return asyncio.run(ace_candidates(self.boond, self.store, "aws", states))

    @property
    def notes(self) -> list[str]:
        return [html.unescape(a["arguments"]["text"]) for a in self.boond.actions.values()]

    def state(self) -> State | None:
        proposal = self.store.get(SUBJECT)
        return proposal.state if proposal else None


@pytest.fixture
def world(table: "Table") -> World:
    return World(table)


def person(email: str) -> dict[str, str]:
    return {"FirstName": "Paul", "LastName": "Autre", "Email": email}


def known(**changes: Any) -> dict[str, Any]:
    """Prospect AWS already knows, for the company of ``World.lead``."""
    values: dict[str, Any] = {
        "company": "Gypaète Logistique",
        "website": "https://gypaete-logistique.example",
        "contact": person("paul@autre.example"),
    }
    return engagement("eng-known", **(values | changes))


def test_a_new_lead_becomes_a_prospect_once(world: World) -> None:
    world.lead()

    done = world.sync()

    (request,) = world.api.requests
    assert request["Catalog"] == "Sandbox" and request["Title"] == "Boond AO3000"
    (context,) = request["Contexts"]
    assert context["Payload"]["Lead"] == {
        "Customer": {
            "CompanyName": "Gypaète Logistique",
            "WebsiteUrl": "https://www.gypaete-logistique.example",
            "Address": {"CountryCode": "FR", "City": "Lyon", "PostalCode": "69001"},
        },
        "Interactions": [
            {
                "SourceType": "Partner",
                "SourceId": "AO3000",
                "SourceName": "BoondManager",
                "InteractionDate": "2026-12-20T00:00:00+00:00",
                "BusinessProblem": "Entrepôt de données",
                "Contact": {
                    "FirstName": "Lina",
                    "LastName": "Fictive",
                    "Email": "lina.fictive@gypaete-logistique.example",
                    "BusinessTitle": "DSI",
                },
            }
        ],
    }
    assert done.new_leads == {partner_central("lead", "eng-new1")}
    assert world.state() is State.WRITTEN
    (note,) = world.notes
    assert "eng-new1" in note and "lina.fictive@gypaete-logistique.example" in note
    assert "confidentiel" not in note
    assert [a["flags"] for a in world.boond.actions.values()] == [set()]

    again = world.sync()
    assert len(world.api.requests) == 1 and len(world.notes) == 1
    assert (again.created, again.linked, again.asked) == ([], [], 0)


def test_the_table_keeps_no_customer_data(world: World) -> None:
    world.lead()
    world.sync()
    stored = str(world.store.table.scan()["Items"]).lower()
    assert not [word for word in ("gypa", "lina", "fictive", "entrep", "dsi") if word in stored]


@pytest.mark.parametrize(
    "changes",
    [
        # Another company name, but the same person.
        {
            "company": "Groupe GL",
            "website": "",
            "contact": person("LINA.FICTIVE@gypaete-logistique.example"),
        },
        {},  # same company, another contact
    ],
)
def test_a_prospect_aws_knows_is_linked_and_nothing_is_written(
    table: "Table", changes: dict[str, Any]
) -> None:
    world = World(table, known(**changes))
    world.lead()

    done = world.sync()

    assert [m.lead.id for m in done.linked] == ["eng-known"]
    assert world.api.requests == [] and world.state() is State.WRITTEN
    assert "sans rien écrire" in world.notes[0]


def uncertain(table: "Table") -> World:
    world = World(table, known(website="", contact=person("x@autre.example")))
    world.lead()
    return world


def test_an_uncertain_match_is_asked_then_linked(table: "Table") -> None:
    world = uncertain(table)
    assert world.sync().asked == 1 and world.state() is State.PROPOSED
    assert world.sync().asked == 1 and len(world.notes) == 1  # still the same question
    assert "À CONFIRMER" in world.notes[0] and world.api.requests == []

    proposal = world.store.get(SUBJECT)
    assert proposal is not None and proposal.review is not None
    world.boond.decide(proposal.review, "ACE validé")
    done = world.sync()

    assert done.confirmed == [OPPORTUNITY.key]
    (link,) = world.store.links_of(OPPORTUNITY)
    assert link.partner_central.id == "eng-known" and world.api.requests == []


def test_a_refused_match_lets_the_prospect_be_created(table: "Table") -> None:
    world = uncertain(table)
    world.sync()
    proposal = world.store.get(SUBJECT)
    assert proposal is not None and proposal.review is not None
    world.boond.decide(proposal.review, "ACE refusé")
    # The creation stops half-way: the question is not asked again, the creation goes on.
    world.api.error = "ThrottlingException"
    assert world.sync().stopped == "ThrottlingException"
    world.api.error = None

    done = world.sync()

    assert done.asked == 0 and [lead.id for _, lead in done.created] == ["eng-new1"]


def test_an_incomplete_lead_is_not_sent_and_says_what_to_fix_once(world: World) -> None:
    world.lead(email1="pas-un-email", function="")

    assert world.sync().incomplete == 1
    assert world.sync().incomplete == 1

    (note,) = world.notes
    assert "fonction du contact" in note and "adresse e-mail valide du contact" in note
    assert world.api.requests == [] and world.state() is None

    world.boond.contacts["5000"] |= {"email1": "lina@gypaete-logistique.example"}
    world.sync()
    assert len(world.notes) == 2 and "adresse e-mail" not in world.notes[1]


@pytest.mark.parametrize("found_again", [True, False])
def test_an_interrupted_creation_is_resumed_without_a_duplicate(
    world: World, monkeypatch: pytest.MonkeyPatch, found_again: bool
) -> None:
    world.lead()
    with monkeypatch.context() as patched:
        patched.setattr(world.store, "mark_written", lambda *_: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            world.sync()
    assert world.state() is State.VALIDATED and len(world.api.leads) == 1
    if not found_again:  # the list of Partner Central is late
        monkeypatch.setattr(world.api, "list_leads", lambda: [])

    world.sync()

    assert world.state() is State.WRITTEN and len(world.api.leads) == 1
    (link,) = world.store.links_of(OPPORTUNITY)
    assert link.partner_central.id == "eng-new1"


def test_a_lead_changed_after_an_interruption_is_sent_as_it_is_now(world: World) -> None:
    world.lead()
    world.api.error = "InternalServerException"
    world.sync()
    world.api.error = None
    world.boond.contacts["5000"]["function"] = "Directrice des données"

    world.sync()

    (request,) = world.api.requests
    assert "Directrice des données" in str(request)


def test_a_refusal_of_partner_central_concerns_one_prospect(world: World) -> None:
    world.lead()
    world.api.error = "ValidationException"
    done = world.sync()
    assert [code for _, code in done.refused] == ["ValidationException"] and done.stopped is None
    assert world.state() is State.ERROR and "ValidationException" in world.notes[0]
    world.api.error = None
    world.sync()  # the same fields are not sent again
    assert world.api.requests == [] and len(world.notes) == 1


def test_two_leads_of_one_company_give_one_prospect(world: World) -> None:
    first, second = world.lead(3000), world.lead(3001)
    done = world.sync()
    assert len(done.created) == 1 and done.waiting == 1
    done = world.sync()
    assert len(world.api.requests) == 1 and len(done.linked) == 1
    leads = {world.store.links_of(ref)[0].partner_central for ref in (first, second)}
    assert len(leads) == 1


def test_the_creations_of_a_run_are_capped(world: World) -> None:
    world.lead(3000)
    world.lead(3001, "Harfang Assurances", "harfang.example")
    world.settings = replace(AUTO, prospects_per_run=1)
    done = world.sync()
    assert (len(done.created), done.waiting) == (1, 1)


def test_without_the_partner_s_decision_nothing_is_created(world: World) -> None:
    world.lead()
    world.settings = replace(AUTO, prospects_automatic=False)
    assert world.sync().unknown == 1
    assert world.api.requests == [] and world.notes == []


def test_only_aws_leads_are_concerned(world: World) -> None:
    world.lead(3000, state=QUALIFIED)
    world.lead(3001, "Harfang Assurances", "harfang.example")
    world.boond.opportunities["3001"]["tools"] = ["azure"]
    done = world.sync()
    assert done == ProspectSync() and world.api.requests == []


def test_an_opportunity_already_declared_is_never_a_prospect(world: World) -> None:
    ref = world.lead()
    subject = Subject(ref, Action.OPPORTUNITY_TO_ACE)
    world.store.propose(subject, "v1")
    assert world.sync() == ProspectSync()


def test_a_lead_is_a_prospect_first_then_an_ace_opportunity(world: World) -> None:
    world.lead()
    world.sync()
    # As a lead: on the map with its prospect, not offered to ACE, not taken back into Boond.
    (account,) = world.account_map().accounts
    assert account.status.value == "lead_to_work" and account.leads == ("eng-new1",)
    assert "eng-new1" in account.next_action
    assert world.candidates() == []
    assert unhandled_leads(world.store, world.api.list_leads(), 10) == []
    assert world.account_map().as_dict()["unmapped"]["leads"] == 0

    world.boond.opportunities["3000"]["state"] = QUALIFIED

    (candidate,) = world.candidates()
    assert candidate.opportunity == OPPORTUNITY
    assert candidate.lead == partner_central("lead", "eng-new1")
    assert [a.status.value for a in world.account_map().accounts] == ["to_register"]


def test_the_enrichment_is_noted_once_then_when_it_changes(world: World) -> None:
    world.lead()
    created = world.sync().new_leads
    assert world.track(created) == ProspectTracking()  # AWS has had no time to answer
    world.api.answer("eng-new1", {})
    assert world.track().empty == 1 and len(world.notes) == 1

    world.api.answer("eng-new1", RICH)
    assert world.track().noted == [OPPORTUNITY.key]
    assert "Prochaine étape conseillée" in world.notes[-1] and "MAP" in world.notes[-1]
    assert world.track().unchanged == 1 and len(world.notes) == 2

    world.api.answer("eng-new1", prospecting(MarketplaceEngagementScore="Low", programs=["MAP"]))
    assert world.track().noted and len(world.notes) == 3
    updates = world.account_map().as_dict()["enrichment_updates"]
    assert len(updates) == 1


def test_a_note_boond_refuses_is_posted_by_the_next_run(world: World) -> None:
    world.lead()
    world.sync()
    world.api.answer("eng-new1", RICH)
    world.boond.errors["boond_actions_create"] = "panne"
    assert world.track().unreported == 1
    world.boond.errors.clear()
    assert world.track().noted


def test_a_nightly_run_links_then_follows(table: "Table") -> None:
    world = World(table, known(prospecting=RICH))
    world.lead()
    world.lead(3001, "Harfang Assurances", "harfang.example")

    synced, tracked = asyncio.run(follow_prospects(world.desk, world.settings))

    assert (len(synced.linked), len(synced.created)) == (1, 1)
    assert tracked.noted == [OPPORTUNITY.key] and tracked.submitted == 0


def test_the_notes_of_a_run_are_capped(world: World) -> None:
    world.lead()
    world.sync()
    world.api.answer("eng-new1", RICH)
    world.settings = replace(AUTO, enrichment_notes_per_run=0)
    assert world.track().more and len(world.notes) == 1


def test_the_enrichment_is_asked_once_and_followed(world: World) -> None:
    world.lead()
    world.sync()
    assert world.track().submitted == 1
    (task,) = world.api.tasks
    assert task["Identifiers"] == ["eng-new1"] and task["Catalog"] == "Sandbox"

    assert world.track().pending == 1
    world.api.statuses["eng-new1"] = ("FAILED", "Société introuvable")
    assert world.track().failed == 1
    assert world.track().failed == 1
    assert len(world.api.tasks) == 1
    assert [n for n in world.notes if "Société introuvable" in n] == [world.notes[-1]]
    assert len(world.notes) == 2


def test_a_lost_lead_proposes_to_disqualify_its_prospect_once(world: World) -> None:
    world.lead()
    world.sync()
    world.boond.opportunities["3000"]["state"] = LOST
    assert world.track().lost == 1
    assert world.track().lost == 0
    assert "disqualifiez-le" in world.notes[-1] and len(world.api.requests) == 1


def test_a_lead_deleted_from_boond_is_left_alone(world: World) -> None:
    world.lead()
    world.sync()
    del world.boond.opportunities["3000"]
    assert world.track() == ProspectTracking()


@pytest.mark.parametrize(("source", "found"), [("AO12", True), ("AO", False), ("12", False)])
def test_a_prospect_from_boond_is_recognised(source: str, found: bool) -> None:
    assert (boond_source(source) == boond("opportunity", 12)) is found
