"""Un lead dans Boond, sans doublon (LEAD-02 côté Boond, LEAD-03)."""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

import pytest
from boond_fakes import FakeBoond
from botocore.exceptions import ClientError
from lead_fakes import FakeLeadReader, engagement, prospecting

from boond_partner_central.boond_companies import (
    company_facts,
    create,
    facts_of,
    find_companies,
    find_contact,
)
from boond_partner_central.boond_records import BoondReadError, BoondWriteError, search_ids
from boond_partner_central.lead_boond import (
    LeadWrites,
    company_arguments,
    contact_arguments,
    note_lines,
    plan_lines,
    write_validated_leads,
)
from boond_partner_central.leads import Lead
from boond_partner_central.mappings import (
    Action,
    MappingStore,
    State,
    Subject,
    boond,
    partner_central,
)
from boond_partner_central.matching import Candidate, CompanyFacts, Person, Score
from boond_partner_central.review_queue import BoondReviewQueue

if TYPE_CHECKING:
    from types_boto3_dynamodb.service_resource import Table

    from boond_partner_central.partner_central_reader import PartnerCentralReader

LEAD = partner_central("lead", "eng-1")
SUBJECT = Subject(LEAD, Action.LEAD_TO_BOOND)
VERSION = "2026-12-17T09:30:00+00:00"
VALIDATOR = boond("resource", 1)


def run(coro: Any) -> Any:
    return asyncio.run(coro)


@pytest.fixture
def boond_api() -> FakeBoond:
    return FakeBoond()


@pytest.fixture
def store(table: "Table") -> MappingStore:
    return MappingStore(table)


def validated(store: MappingStore, target: Any = None, score: float | None = None) -> None:
    store.propose(SUBJECT, VERSION, score=score, target=target)
    store.validate(SUBJECT, VERSION, "boond:action:9")


def write(
    store: MappingStore, boond_api: FakeBoond, reader: FakeLeadReader, validator: Any = VALIDATOR
) -> LeadWrites:
    queue = BoondReviewQueue(boond_api)
    pc = cast("PartnerCentralReader", reader)
    return asyncio.run(write_validated_leads(store, queue, pc, validator))


# ---- Lecture Boond ----


def test_search_ids_reads_both_row_formats() -> None:
    text = "\n".join(
        [
            "Total: 3",
            "",
            "[company #12] Acme",
            "[#13] | name: Beta",
            "[contact #14] J",
            "[company #12]",
        ]
    )
    assert search_ids(text, "company") == ["12", "13"]
    assert search_ids(text, "contact") == ["13", "14"]


def test_company_facts_read_legal_id_email_and_country(boond_api: FakeBoond) -> None:
    ref = boond_api.company(
        7,
        name="Fictive SAS",
        website="fictive.example",
        email1="contact@fictive.example",
        siret="12345678200002",
        country="France",
    )
    found = run(company_facts(boond_api, ref))
    assert found == CompanyFacts(
        "Fictive SAS", "fictive.example", ("contact@fictive.example",), "12345678200002", "FR"
    )
    assert facts_of({"attributes": {"name": "Nue", "country": "Atlantide"}}).country == ""


def test_find_companies_by_domain_contact_and_name(boond_api: FakeBoond) -> None:
    boond_api.company(1, name="Fictive Industrie", email1="info@fictive-industrie.example")
    boond_api.company(2, name="FI Groupe")  # trouvée par l'e-mail de son contact
    boond_api.contact(
        20, 2, firstName="Paul", lastName="Fi", email1="paul@fictive-industrie.example"
    )
    boond_api.company(3, name="Fictive Industrie", website="autre-fictive.example")  # homonyme
    boond_api.company(4, name="Sans Rapport")
    lead = Lead.from_engagement(engagement())

    found = run(find_companies(boond_api, lead.facts))

    assert [c.key.id for c in found] == ["1", "2", "3"]
    assert found[0].score.certain
    assert not found[1].score.certain  # même domaine, autre nom : à confirmer
    assert not found[2].score.certain  # même nom, autre domaine : à confirmer


def test_find_companies_skips_contacts_without_company(boond_api: FakeBoond) -> None:
    boond_api.contacts["30"] = {
        "firstName": "Seule",
        "lastName": "X",
        "email1": "s@fictive.example",
    }
    facts = CompanyFacts("Fictive", emails=("a@fictive.example",))
    assert run(find_companies(boond_api, facts)) == []


def test_find_contact_by_email_or_name_in_the_same_company(boond_api: FakeBoond) -> None:
    company = boond_api.company(1, name="Fictive")
    boond_api.company(2, name="Autre")
    boond_api.contact(
        20, 2, firstName="Jeanne", lastName="Fictive", email1="jeanne@fictive.example"
    )
    boond_api.contact(21, 1, firstName="Jeanne", lastName="Fictive", email1="")
    person = Person("Jeanne", "Fictive", "jeanne@fictive.example")
    assert run(find_contact(boond_api, company, person)) == boond("contact", 21)
    assert run(find_contact(boond_api, company, Person("Luc", "Absent"))) is None


def test_create_reports_refusals_and_missing_ids(boond_api: FakeBoond) -> None:
    boond_api.errors["boond_companies_create"] = "422 nom requis"
    with pytest.raises(BoondWriteError, match="422 nom requis"):
        run(create(boond_api, "boond_companies_create", "company", {"name": ""}))
    boond_api.errors["boond_companies_create"] = ""
    with pytest.raises(BoondWriteError, match="sans message"):
        run(create(boond_api, "boond_companies_create", "company", {"name": "X"}))
    del boond_api.errors["boond_companies_create"]
    boond_api._boond_companies_create = lambda arguments: boond_fake_result("✅ créé")  # type: ignore[method-assign]
    with pytest.raises(BoondWriteError, match="introuvable"):
        run(create(boond_api, "boond_companies_create", "company", {"name": "X"}))
    assert issubclass(BoondWriteError, BoondReadError)


def boond_fake_result(text: str) -> Any:
    from boond_fakes import result

    return result(text)


# ---- Texte de la proposition ----


def candidate(certain: bool) -> Candidate[Any]:
    value = 0.95 if certain else 0.62
    return Candidate(boond("company", 7), CompanyFacts("Fictive SA"), Score(value, ("raison",)))


def test_plan_lines_say_what_will_be_written() -> None:
    lead = Lead.from_engagement(engagement())
    new = plan_lines(lead, None)
    assert new[1] == (
        "- Société : créer « Fictive Industrie SAS » "
        "(https://www.fictive-industrie.example, Lyon, FR) ; aucune société Boond proche."
    )
    assert new[2].startswith("- Contact : reprendre Jeanne Fictive s'il existe déjà")
    assert "rapprochement sûr, score 0.95 : raison" in plan_lines(lead, candidate(True))[1]
    unsure = plan_lines(lead, candidate(False))[1]
    assert "RAPPROCHEMENT À CONFIRMER" in unsure and unsure.endswith("sinon, refuse.")
    nobody = Lead.from_engagement(engagement(contact={}, website=""))
    nobody = Lead(nobody.ref, nobody.version, "Sans Site", contact=None)
    assert (
        plan_lines(nobody, None)[1]
        == "- Société : créer « Sans Site » ; aucune société Boond proche."
    )
    assert "aucun nom complet" in plan_lines(nobody, None)[2]


def test_arguments_and_note() -> None:
    lead = Lead.from_engagement(engagement(prospecting=prospecting(SolutionScore="High")))
    assert company_arguments(lead)["country"] == "France"
    arguments = contact_arguments(lead, boond("company", 7))
    assert arguments is not None and arguments["companyId"] == "7"
    assert contact_arguments(Lead(lead.ref, lead.version, "X"), boond("company", 7)) is None
    long = Lead(lead.ref, lead.version, "X", business_problem="b" * 900)
    note = note_lines(long, boond("company", 7))
    assert note[:2] == [
        "Co-sell AWS · lead Partner Central eng-1",
        "Lead AWS rattaché à la société Boond 7 après validation.",
    ]
    assert max(len(line) for line in note) <= 500


# ---- Écriture après validation ----


def test_a_validated_lead_is_written_once(store: MappingStore, boond_api: FakeBoond) -> None:
    reader = FakeLeadReader(engagement())
    validated(store)

    done = write(store, boond_api, reader)

    assert done.written == [SUBJECT.describe(VERSION)]
    (company_id,) = boond_api.companies
    (contact_id,) = boond_api.contacts
    assert boond_api.companies[company_id]["name"] == "Fictive Industrie SAS"
    assert boond_api.contact_company[contact_id] == company_id
    (action,) = boond_api.actions.values()
    assert action["arguments"]["contactId"] == contact_id
    assert action["arguments"]["companyId"] == company_id
    assert action["flags"] == set()
    proposal = store.get(SUBJECT)
    assert proposal is not None and proposal.state is State.WRITTEN
    assert proposal.target == boond("company", company_id)
    assert [link.boond for link in store.links_of(LEAD)] == [boond("company", company_id)]

    again = write(store, boond_api, reader)

    assert again == LeadWrites()
    assert (len(boond_api.companies), len(boond_api.contacts), len(boond_api.actions)) == (1, 1, 1)


def test_the_validated_company_and_its_contact_are_reused(
    store: MappingStore, boond_api: FakeBoond
) -> None:
    company = boond_api.company(7, name="Fictive SA")
    boond_api.contact(
        70,
        7,
        firstName="Jeanne",
        lastName="Fictive",
        email1="jeanne.fictive@fictive-industrie.example",
    )
    validated(store, target=company, score=0.62)

    done = write(store, boond_api, FakeLeadReader(engagement()))

    assert done.written
    assert set(boond_api.companies) == {"7"} and set(boond_api.contacts) == {"70"}
    (action,) = boond_api.actions.values()
    assert action["arguments"]["contactId"] == "70"


def test_a_company_created_since_the_proposal_is_reused(
    store: MappingStore, boond_api: FakeBoond
) -> None:
    validated(store)
    boond_api.company(8, name="Fictive Industrie", email1="info@fictive-industrie.example")

    write(store, boond_api, FakeLeadReader(engagement()))

    assert set(boond_api.companies) == {"8"}


def test_an_interrupted_write_resumes_without_duplicate(
    table: "Table", store: MappingStore, boond_api: FakeBoond
) -> None:
    reader = FakeLeadReader(
        engagement(website="", contact={"FirstName": "Jeanne", "LastName": "Fictive"})
    )
    validated(store)
    boond_api.errors["boond_actions_create"] = "503 Boond indisponible"

    first = write(store, boond_api, reader)

    assert first.retry == [SUBJECT.describe(VERSION)]
    proposal = store.get(SUBJECT)
    assert proposal is not None and proposal.state is State.VALIDATED
    assert proposal.created is not None
    del boond_api.errors["boond_actions_create"]
    later = (datetime.now(UTC) + timedelta(hours=1)).isoformat(timespec="seconds")
    next_run = MappingStore(table, clock=lambda: later)  # la réservation a expiré

    second = write(next_run, boond_api, reader)

    assert second.written == [SUBJECT.describe(VERSION)]
    assert (len(boond_api.companies), len(boond_api.contacts), len(boond_api.actions)) == (1, 1, 1)


def test_a_lead_being_written_by_another_run_is_left_alone(
    store: MappingStore, boond_api: FakeBoond
) -> None:
    validated(store)
    assert store.claim(SUBJECT, VERSION)

    done = write(store, boond_api, FakeLeadReader(engagement()))

    assert done.busy == [SUBJECT.describe(VERSION)]
    assert boond_api.calls == []


def test_a_lead_gone_from_partner_central_is_an_error(
    store: MappingStore, boond_api: FakeBoond
) -> None:
    validated(store)

    done = write(store, boond_api, FakeLeadReader())

    assert done.failed == [SUBJECT.describe(VERSION)]
    proposal = store.get(SUBJECT)
    assert proposal is not None and proposal.error_code == "lead_not_found"


def test_without_contact_the_note_goes_to_the_validator(
    store: MappingStore, boond_api: FakeBoond
) -> None:
    reader = FakeLeadReader(engagement(contact={"Email": "x@fictive-industrie.example"}))
    reader.leads["eng-1"]["Contexts"][0]["Payload"]["Lead"]["Interactions"].pop(0)
    validated(store)

    done = write(store, boond_api, reader)

    assert done.written
    assert boond_api.contacts == {}
    (action,) = boond_api.actions.values()
    assert action["arguments"]["resourceId"] == "1"


def test_without_contact_nor_validator_the_write_waits(
    store: MappingStore, boond_api: FakeBoond
) -> None:
    reader = FakeLeadReader(engagement(contact={}))
    reader.leads["eng-1"]["Contexts"][0]["Payload"]["Lead"]["Interactions"].pop(0)
    validated(store)

    done = write(store, boond_api, reader, validator=None)

    assert done.retry == [SUBJECT.describe(VERSION)]


def test_only_validated_lead_proposals_are_written(
    store: MappingStore, boond_api: FakeBoond
) -> None:
    store.propose(SUBJECT, VERSION)  # en attente du commercial
    other = Subject(boond("opportunity", 7), Action.OPPORTUNITY_TO_ACE)
    store.propose(other, "v1")
    store.validate(other, "v1", "boond:action:8")

    done = write(store, boond_api, FakeLeadReader(engagement()))

    assert done == LeadWrites()
    assert boond_api.calls == []


def test_a_proposal_changed_during_the_write_is_skipped(
    store: MappingStore, boond_api: FakeBoond, monkeypatch: pytest.MonkeyPatch
) -> None:
    validated(store)
    original = store.mark_written

    def changed(subject: Subject, version: str, target: Any) -> None:
        store._table.update_item(  # un autre run change la version entre-temps
            Key=subject.key,
            UpdateExpression="SET version = :v",
            ExpressionAttributeValues={":v": "autre"},
        )
        original(subject, version, target)

    monkeypatch.setattr(store, "mark_written", changed)

    done = write(store, boond_api, FakeLeadReader(engagement()))

    assert done == LeadWrites()


class ThrottledReader(FakeLeadReader):
    def get_lead(self, identifier: str) -> dict[str, Any]:
        raise ClientError(
            {"Error": {"Code": "ThrottlingException", "Message": "x"}}, "GetEngagement"
        )


def test_a_throttled_read_is_retried(store: MappingStore, boond_api: FakeBoond) -> None:
    validated(store)
    done = write(store, boond_api, ThrottledReader(engagement()))
    assert done.retry == [SUBJECT.describe(VERSION)]
    proposal = store.get(SUBJECT)
    assert proposal is not None and proposal.state is State.VALIDATED


def test_nameless_facts_and_people_search_only_what_they_have(boond_api: FakeBoond) -> None:
    assert run(find_companies(boond_api, CompanyFacts("—"))) == []
    company = boond_api.company(1, name="Fictive")
    boond_api.contact(10, 1, firstName="", lastName="Seul", email1="seul@fictive.example")
    assert run(find_contact(boond_api, company, Person("", "Seul", "seul@fictive.example"))) == (
        boond("contact", 10)
    )
    assert run(find_contact(boond_api, company, Person("", "Seul"))) is None
