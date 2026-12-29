"""Boond opportunities that are still leads: which ones, and what is known of them.

With ``Settings.prospect_states``, an open Boond opportunity that carries the AWS tool and is in
one of these states is a **prospect** of Partner Central, not an ACE opportunity yet. One that
was already declared in ACE, or whose declaration is under way, stays an ACE opportunity: an
opportunity is never both. Once its state moves on, it is declared in ACE as any other one
(``ace_candidates``), and keeps its link with the prospect.
"""

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass

from boond_partner_central.account_sources import BoondOpportunity, open_opportunities
from boond_partner_central.boond_records import flag_id
from boond_partner_central.confirmation import EXPIRED
from boond_partner_central.mappings import Action, MappingStore, Ref, State, Subject
from boond_partner_central.review_queue import ToolCaller
from boond_partner_central.scope import Perimeter
from boond_partner_central.settings import Settings


@dataclass(frozen=True)
class AwsOpportunity:
    """Open Boond opportunity with the AWS tool, and its links with Partner Central."""

    boond: BoondOpportunity
    early: bool
    """In one of ``Settings.prospect_states``."""
    lead: Ref | None
    """Prospect it is linked to."""
    declared: bool
    """In ACE, or on its way there."""

    @property
    def ref(self) -> Ref:
        return self.boond.ref

    @property
    def is_prospect(self) -> bool:
        return self.early and not self.declared


def linked(store: MappingStore, opportunity: Ref, kind: str) -> Ref | None:
    """Partner Central object of ``kind`` linked to a Boond opportunity."""
    found = (link.partner_central for link in store.links_of(opportunity))
    return next((ref for ref in found if ref.kind == kind), None)


def in_ace(store: MappingStore, opportunity: Ref) -> bool:
    """Whether ``opportunity`` is in ACE, or was proposed for it.

    A declaration in error is over, unless its confirmation expired: it is then asked again.
    """
    if linked(store, opportunity, "opportunity") is not None:
        return True
    proposal = store.get(Subject(opportunity, Action.OPPORTUNITY_TO_ACE))
    if proposal is None:
        return False
    return proposal.state is not State.ERROR or proposal.error_code == EXPIRED


def with_links(
    store: MappingStore, found: Iterable[BoondOpportunity], settings: Settings
) -> list[AwsOpportunity]:
    """The AWS opportunities among ``found``, with what the table knows of them."""
    return [
        AwsOpportunity(
            boond=opportunity,
            early=opportunity.state in settings.prospect_states,
            lead=linked(store, opportunity.ref, "lead"),
            declared=in_ace(store, opportunity.ref),
        )
        for opportunity in found
        if opportunity.aws
    ]


async def open_in_scope(client: ToolCaller, settings: Settings) -> list[BoondOpportunity]:
    """Open AWS opportunities within ``Settings.accounts_flag`` and ``Settings.scope``."""
    name = settings.accounts_flag
    flag = await flag_id(client, name) if name else None
    perimeter = Perimeter(client, settings.scope)
    found = await open_opportunities(client, settings, flag)
    return [o for o in found if o.aws and await perimeter.contains(o.ref)]


async def aws_leads(
    store: MappingStore, found: Iterable[BoondOpportunity], settings: Settings
) -> list[AwsOpportunity]:
    """``with_links``, off the event loop."""
    return await asyncio.to_thread(with_links, store, list(found), settings)
