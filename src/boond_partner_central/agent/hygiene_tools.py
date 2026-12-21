"""Outil de Claude pour l'hygiène du pipeline (HYG-01), en lecture seule.

``pipeline_gaps`` compare chaque opportunité ACE à l'opportunité Boond qui lui
est liée dans la table, et signale les opportunités dormantes. Il ne propose et
n'écrit rien : la synthèse du lundi le cite, la synchro peut s'en servir pour
proposer une correction (``pipeline_update``).
"""

import asyncio
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from anthropic import beta_async_tool
from anthropic.lib.tools import BetaAsyncFunctionTool, ToolError
from botocore.exceptions import BotoCoreError, ClientError
from mcp.shared.exceptions import MCPError

from boond_partner_central.agent.tools import as_json
from boond_partner_central.hygiene import DORMANT_AFTER, PairReview, review_pipeline, state_labels
from boond_partner_central.mappings import MappingStore
from boond_partner_central.partner_central_reader import PartnerCentralReader
from boond_partner_central.review_queue import ToolCaller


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
    states: Mapping[int, str],
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> list[BetaAsyncFunctionTool[Any]]:
    """Écarts entre Boond et ACE (lecture seule) ; ``states`` vient de ``Settings.boond_states``."""

    @beta_async_tool
    async def pipeline_gaps() -> str:
        """Écarts entre Boond et ACE, et opportunités dormantes, sur tout le catalog.

        Compare chaque opportunité ACE à l'opportunité Boond liée (rapprochement
        validé ou déclaration écrite). Types d'écart : stage (l'étape ACE ne
        correspond pas à l'état Boond ; boond donne l'étape ACE attendue),
        close_date (dates de clôture différentes), spend (pas de dépense AWS
        estimée dans ACE), dormant (opportunité ouverte sans changement depuis
        30 jours), boond_unreadable. Une opportunité ACE sans lien Boond n'est
        signalée que si elle dort. Ne renvoie que les opportunités avec écart.
        """
        try:
            reviews, labels = await asyncio.gather(
                review_pipeline(reader, store, client, now(), states), state_labels(client)
            )
        except (BotoCoreError, ClientError, MCPError) as error:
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
