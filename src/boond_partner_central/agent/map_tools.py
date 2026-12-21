"""Outil de Claude pour la carte des comptes (MAP-01, MAP-02), en lecture seule.

``account_map`` classe les sociétés Boond du périmètre (``boond_partner_central.account_map``)
et donne leur prochaine action, en JSON ou en rapport Markdown
(``boond_partner_central.account_report``). Il ne propose et n'écrit rien. La carte est
calculée une fois par run (``AccountMaps``) : la synthèse du lundi joint le
même rapport que celui que Claude a lu.
"""

import asyncio
from datetime import UTC, date, datetime
from typing import Any, Literal

from anthropic import beta_async_tool
from anthropic.lib.tools import BetaAsyncFunctionTool, ToolError
from botocore.exceptions import BotoCoreError, ClientError
from mcp.shared.exceptions import MCPError

from boond_partner_central.account_map import AccountMap, build_account_map
from boond_partner_central.account_report import render
from boond_partner_central.account_sources import Sources
from boond_partner_central.agent.tools import as_json
from boond_partner_central.boond_records import BoondReadError
from boond_partner_central.settings import Settings

READ_ERRORS = (BotoCoreError, ClientError, MCPError, BoondReadError)
"""Échecs de lecture de la carte (Boond, Partner Central, table)."""


def today() -> date:
    return datetime.now(UTC).date()


class AccountMaps:
    """Carte des comptes du run, calculée au premier besoin puis réutilisée."""

    def __init__(self, sources: Sources, settings: Settings) -> None:
        self._sources = sources
        self._settings = settings
        self._lock = asyncio.Lock()
        self._built: AccountMap | None = None

    async def get(self) -> AccountMap:
        async with self._lock:
            if self._built is None:
                self._built = await build_account_map(
                    self._sources, settings=self._settings, today=today()
                )
            return self._built


def map_tools(maps: AccountMaps) -> list[BetaAsyncFunctionTool[Any]]:
    """Carte des comptes Boond (lecture seule)."""

    @beta_async_tool
    async def account_map(output: Literal["json", "markdown"] = "json") -> str:
        """Carte des comptes Boond : statut co-sell et prochaine action de chaque société.

        Statuts, du plus fort au plus faible (le premier qui s'applique l'emporte) :
        active_co_sell (opportunité ACE ouverte liée ou sûrement ce client),
        to_register (opportunité Boond « aws » ouverte non déclarée dans ACE),
        lead_to_work (lead Partner Central lié ou sûrement cette société, non refusé),
        no_signal (opportunité Boond ouverte sans composante AWS). Périmètre : les
        sociétés avec un signal AWS ou une opportunité ouverte ; avec un flag de
        périmètre (scope), ses seules sociétés. unmapped compte les signaux sans société
        Boond du périmètre. La prochaine action est calculée par des règles fixes.

        Args:
            output: json pour analyser la carte ; markdown pour le rapport prêt à
                afficher, groupé par statut, à reprendre tel quel quand on demande
                la carte ou le rapport des comptes.
        """
        try:
            found = await maps.get()
        except READ_ERRORS as error:
            raise ToolError(f"carte des comptes impossible : {error}") from error
        return render(found) if output == "markdown" else as_json(found.as_dict())

    return [account_map]
