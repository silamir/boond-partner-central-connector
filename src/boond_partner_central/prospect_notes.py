"""Notes about a prospect on its Boond opportunity, each posted only once.

A note has nothing to decide and carries no flag. What was last said is kept in the links and
proposals table (``pk`` = the Boond opportunity, ``sk`` = ``prospect-note#<kind>``) as a
fingerprint, never as text. It is claimed there before the note is posted, so that two runs never
post the same one; if Boond refuses the note, the claim is undone and the next run tries again.
"""

import asyncio
import hashlib
from enum import StrEnum
from typing import Final

from botocore.exceptions import ClientError
from mcp.shared.exceptions import MCPError

from boond_partner_central.mappings import PARTITION_KEY, SORT_KEY, MappingStore, Ref
from boond_partner_central.review_queue import Anchor, BoondReviewQueue, ReviewError

NOTE_ERRORS: Final = (ReviewError, MCPError, ValueError)
"""Failures to post a note in Boond."""


class Kind(StrEnum):
    INCOMPLETE = "incomplete"
    """What to fix in Boond before the prospect can be created."""
    LOST = "lost"
    """The Boond opportunity is lost: the prospect is to be disqualified."""
    NOT_ENRICHED = "not-enriched"
    """AWS could not enrich the prospect."""


def _claim(store: MappingStore, opportunity: Ref, kind: Kind, said: str) -> bool:
    try:
        store.table.put_item(
            Item={
                PARTITION_KEY: opportunity.key,
                SORT_KEY: f"prospect-note#{kind.value}",
                "said": said,
            },
            ConditionExpression="attribute_not_exists(pk) OR said <> :said",
            ExpressionAttributeValues={":said": said},
        )
    except ClientError as error:
        if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise
    return True


async def post(queue: BoondReviewQueue, opportunity: Ref, lines: list[str]) -> bool:
    """Post a note on the opportunity; ``False`` if Boond refuses it."""
    try:
        await queue.post_report(Anchor(opportunity), lines)
    except NOTE_ERRORS:
        return False
    return True


async def post_once(
    store: MappingStore, queue: BoondReviewQueue, opportunity: Ref, kind: Kind, lines: list[str]
) -> bool:
    """Post a note unless the last one of this ``kind`` said the same."""
    said = hashlib.sha256("\n".join(lines).encode()).hexdigest()[:16]
    if not await asyncio.to_thread(_claim, store, opportunity, kind, said):
        return False
    if await post(queue, opportunity, lines):
        return True
    await asyncio.to_thread(_claim, store, opportunity, kind, "")
    return False
