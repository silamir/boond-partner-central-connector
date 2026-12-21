"""Leads Partner Central : lecture, enrichissement, motion et reprise incrémentale (LEAD-01)."""

from typing import TYPE_CHECKING

import pytest
from lead_fakes import MODIFIED, engagement, prospecting

from boond_partner_central.leads import (
    MOTION_LABELS,
    Enrichment,
    Lead,
    Motion,
    unhandled_leads,
    version_of,
)
from boond_partner_central.mappings import Action, MappingStore, Subject, boond, partner_central

if TYPE_CHECKING:
    from types_boto3_dynamodb.service_resource import Table


def test_lead_reads_customer_latest_contact_and_need() -> None:
    lead = Lead.from_engagement(engagement())
    assert lead.ref == partner_central("lead", "eng-1")
    assert lead.version == MODIFIED
    assert (lead.company, lead.city, lead.postal_code, lead.country) == (
        "Fictive Industrie SAS",
        "Lyon",
        "69001",
        "FR",
    )
    assert lead.contact is not None
    assert (lead.contact.first_name, lead.contact.email, lead.contact.title) == (
        "Jeanne",
        "jeanne.fictive@fictive-industrie.example",
        "DSI",
    )
    assert (lead.use_case, lead.source) == ("Data Lake", "Webinaire")
    assert lead.business_problem.startswith("Les rapports")
    assert lead.facts.domains == frozenset({"fictive-industrie.example"})


def test_lead_without_contact_name_or_context() -> None:
    nameless = Lead.from_engagement(engagement(contact={"Email": "x@fictive.example"}))
    assert nameless.contact is not None
    assert nameless.contact.first_name == "Paul"  # l'interaction précédente nomme quelqu'un
    bare = Lead.from_engagement({"Id": "eng-9", "Title": "Lead nu", "CreatedAt": "2026-12-01"})
    assert (bare.company, bare.version, bare.contact) == ("Lead nu", "2026-12-01", None)
    assert bare.enrichment.empty
    assert bare.facts.domains == frozenset()
    assert "Contact : aucun dans le lead" in bare.lines()


def test_enrichment_reads_aws_scores_programs_and_channel() -> None:
    lead = Lead.from_engagement(
        engagement(
            prospecting=prospecting(
                SolutionScore="High",
                MarketplaceEngagementScore="Low",
                SolutionCategory="Analytics",
                programs=["Pioneer Credits Program"],
            ),
            insights={
                "LeadReadinessScore": "Medium",
                "ChannelRecommendation": {
                    "RecommendedChannel": "Email",
                    "BestOutreachWindows": [
                        {"Day": "TUESDAY", "StartTimeUtc": "08:00", "EndTimeUtc": "10:00"}
                    ],
                },
            },
        )
    )
    found = lead.enrichment
    assert (found.solution_score, found.readiness_score, found.channel) == (
        "High",
        "Medium",
        "Email",
    )
    assert found.windows == ("mardi 08:00 à 10:00 UTC",)
    lines = found.lines()
    assert lines[0] == "Scores AWS : solution High, Marketplace Low, maturité du lead Medium"
    assert "Programmes éligibles : Pioneer Credits Program" in lines
    assert "Profil du compte : Mid-Market, 201-500, Industrial Machinery" in lines
    assert lines[-1] == "Créneaux de contact : mardi 08:00 à 10:00 UTC"
    assert Enrichment().lines() == ["Enrichissement AWS : aucun pour ce lead"]


@pytest.mark.parametrize(
    ("insights", "expected"),
    [
        ({"SolutionScore": "High", "programs": ["Partner-Led Sales Motion"]}, Motion.PARTNER_LED),
        ({"SolutionScore": "HIGH"}, Motion.CO_SELL),
        ({"SolutionScore": "Low", "MarketplaceEngagementScore": "High"}, Motion.MARKETPLACE),
        ({"SolutionScore": "Medium"}, Motion.NURTURE),
    ],
)
def test_motion_follows_the_aws_enrichment(insights: dict[str, object], expected: Motion) -> None:
    lead = Lead.from_engagement(engagement(prospecting=prospecting(**insights)))
    assert lead.motion is expected
    assert lead.lines()[-1] == f"Motion recommandée : {MOTION_LABELS[expected]}"


def test_high_lead_readiness_alone_means_co_sell() -> None:
    lead = Lead.from_engagement(engagement(insights={"LeadReadinessScore": "High"}))
    assert lead.motion is Motion.CO_SELL


def test_lines_show_the_lead_for_the_seller() -> None:
    lines = Lead.from_engagement(engagement()).lines()
    assert lines[:3] == [
        "Lead Partner Central eng-1 (Webinaire)",
        "Société : Fictive Industrie SAS, https://www.fictive-industrie.example, 69001 Lyon, FR",
        "Secteur : Manufacturing, segment Medium, maturité AWS Early",
    ]
    assert "Contact : Jeanne Fictive, DSI, jeanne.fictive@fictive-industrie.example" in lines


def test_version_falls_back_to_creation_date() -> None:
    assert version_of({"CreatedAt": "2026-12-01"}) == "2026-12-01"
    assert version_of({"ModifiedAt": "2026-12-02", "CreatedAt": "2026-12-01"}) == "2026-12-02"


def summary(ident: str, modified: str) -> dict[str, str]:
    return {"Id": ident, "ModifiedAt": modified}


def test_unhandled_leads_resume_where_the_last_run_stopped(table: "Table") -> None:
    store = MappingStore(table)
    linked, decided, pending, changed = (partner_central("lead", f"eng-{n}") for n in range(1, 5))
    store.propose(Subject(linked, Action.LEAD_TO_BOOND), "2026-12-01")
    store.validate(Subject(linked, Action.LEAD_TO_BOOND), "2026-12-01", "boond:action:1")
    store.mark_written(Subject(linked, Action.LEAD_TO_BOOND), "2026-12-01", boond("company", 1))
    store.propose(Subject(decided, Action.LEAD_TO_BOOND), "2026-12-02")
    store.refuse(Subject(decided, Action.LEAD_TO_BOOND), "2026-12-02", "boond:action:2")
    store.propose(Subject(pending, Action.LEAD_TO_BOOND), "2026-12-03")
    store.propose(Subject(changed, Action.LEAD_TO_BOOND), "2026-12-04")
    summaries = [
        summary("eng-1", "2026-12-01"),
        summary("eng-2", "2026-12-02"),
        summary("eng-3", "2026-12-03"),  # en attente, inchangé : pas relu
        summary("eng-4", "2026-12-14"),  # en attente, modifié depuis
        summary("eng-5", "2026-12-10"),  # nouveau
        summary("eng-6", "2026-12-16"),  # nouveau, le plus récent
    ]

    found = unhandled_leads(store, summaries, limit=10)

    assert [(c.lead.id, c.version, c.pending_version) for c in found] == [
        ("eng-6", "2026-12-16", None),
        ("eng-4", "2026-12-14", "2026-12-04"),
        ("eng-5", "2026-12-10", None),
    ]
    assert [c.lead.id for c in unhandled_leads(store, summaries, limit=2)] == ["eng-6", "eng-4"]
