"""Claude's tool for the AWS invitations waiting for an answer, read only.

``pending_invitations`` lists the engagement invitations received and not answered yet, with
their expiry date and the Boond objects they were matched with when they were reported in
Boond (``boond_partner_central.invitations``). Accepting or refusing one is done in Partner
Central, by a person.
"""

import asyncio
from typing import Any

from anthropic import beta_async_tool
from anthropic.lib.tools import BetaAsyncFunctionTool, ToolError
from botocore.exceptions import BotoCoreError, ClientError

from boond_partner_central.agent.tools import as_json
from boond_partner_central.invitations import Invitation, InvitationNotices
from boond_partner_central.mappings import MappingStore
from boond_partner_central.partner_central_reader import PartnerCentralReader

MAX_DETAILED = 20
"""Invitations detailed per call, those that expire first."""


def _pending(reader: PartnerCentralReader, store: MappingStore) -> dict[str, Any]:
    summaries = sorted(
        reader.list_pending_invitations(), key=lambda s: str(s.get("ExpirationDate") or "9999")
    )
    notices = InvitationNotices(store.table).all() if summaries else {}
    listed = []
    for summary in summaries[:MAX_DETAILED]:
        invitation = Invitation.from_payload(reader.get_invitation(str(summary["Id"])))
        notice = notices.get(invitation.ref)
        company = notice.company if notice else None
        opportunity = notice.opportunity if notice else None
        listed.append(
            {
                "invitation": invitation.ref.key,
                "kind": invitation.kind_label,
                "customer": invitation.customer.name,
                "title": invitation.title,
                "expires": invitation.expires[:10] or None,
                "boond_company": company.key if company else None,
                "boond_opportunity": opportunity.key if opportunity else None,
            }
        )
    return {"total": len(summaries), "invitations": listed}


def invitation_tools(
    reader: PartnerCentralReader, store: MappingStore
) -> list[BetaAsyncFunctionTool[Any]]:
    """AWS invitations waiting for an answer (read only)."""

    @beta_async_tool
    async def pending_invitations() -> str:
        """Invitations AWS reçues et pas encore acceptées, celles qui expirent d'abord.

        Une invitation (opportunité, lead ou plan de compte) ne devient une
        opportunité ACE ou un lead qu'une fois acceptée dans Partner Central, par
        une personne, avant sa date d'expiration (expires). boond_company et
        boond_opportunity sont les objets Boond les plus probables, s'ils sont connus.
        """
        try:
            return as_json(await asyncio.to_thread(_pending, reader, store))
        except (BotoCoreError, ClientError) as error:
            raise ToolError(f"lecture des invitations impossible : {error}") from error

    return [pending_invitations]
