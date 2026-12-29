"""Claude's tool for pipeline hygiene, read only.

``pipeline_gaps`` compares each ACE opportunity with the Boond opportunity
linked to it in the table, and reports the dormant opportunities. It proposes
and writes nothing: the Monday digest quotes it, and the sync can use it to
propose a fix (``pipeline_update``).
"""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from anthropic import beta_async_tool
from anthropic.lib.tools import BetaAsyncFunctionTool, ToolError
from botocore.exceptions import BotoCoreError, ClientError
from mcp.shared.exceptions import MCPError

from boond_partner_central.agent.tools import as_json
from boond_partner_central.boond_records import BoondReadError
from boond_partner_central.hygiene import DORMANT_AFTER, PairReview, review_pipeline, state_labels
from boond_partner_central.mappings import MappingStore
from boond_partner_central.partner_central_reader import PartnerCentralReader
from boond_partner_central.review_queue import ToolCaller
from boond_partner_central.settings import Settings


def _pair(review: PairReview, labels: dict[int, str]) -> dict[str, Any]:
    boond = review.boond
    return {
        "ace": review.ace.ref.key,
        "ace_stage": review.ace.stage,
        "boond": boond.ref.key if boond else None,
        "boond_state": None if boond is None or boond.state is None else labels.get(boond.state),
        "gaps": [{"kind": gap.kind, "boond": gap.boond, "ace": gap.ace} for gap in review.gaps],
    }


def hygiene_tools(
    reader: PartnerCentralReader,
    store: MappingStore,
    client: ToolCaller,
    settings: Settings,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> list[BetaAsyncFunctionTool[Any]]:
    """Gaps between Boond and ACE (read only), per the states and amount ratio of ``settings``."""

    @beta_async_tool
    async def pipeline_gaps() -> str:
        """Écarts entre Boond et ACE, et opportunités dormantes, sur tout le catalog.

        Compare chaque opportunité ACE à l'opportunité Boond liée (rapprochement
        validé ou déclaration écrite). Types d'écart : stage (l'étape ACE ne
        correspond pas à l'état Boond ; boond donne l'étape ACE attendue),
        close_date (dates de clôture différentes), spend (pas de dépense AWS
        estimée dans ACE), amount (le montant Boond et douze mois de dépense AWS
        dans ACE ne sont pas du même ordre de grandeur : une information à vérifier,
        jamais une correction à proposer), dormant (opportunité ouverte sans changement depuis
        30 jours), boond_unreadable. Une opportunité ACE sans lien Boond n'est
        signalée que si elle dort, et jamais si AWS l'a rejetée. Ne renvoie que
        les opportunités avec écart.
        """
        try:
            reviews, labels = await asyncio.gather(
                review_pipeline(reader, store, client, now(), settings), state_labels(client)
            )
        except (BotoCoreError, ClientError, MCPError, BoondReadError) as error:
            raise ToolError(f"comparaison impossible : {error}") from error
        flagged = [review for review in reviews if review.gaps]
        return as_json(
            {
                "compared": sum(1 for review in reviews if review.boond is not None),
                "ace_opportunities": len(reviews),
                "dormant_after_days": DORMANT_AFTER.days,
                "with_gaps": [_pair(review, labels) for review in flagged],
            }
        )

    return [pipeline_gaps]
