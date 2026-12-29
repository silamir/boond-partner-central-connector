"""Claude's tool for the account map, read only.

``account_map`` classifies the Boond companies in scope
(``boond_partner_central.account_map``) and gives their next action, as JSON or
as a Markdown report (``boond_partner_central.account_report``). It proposes and
writes nothing. The map is computed once per run (``AccountMaps``): the Monday
digest attaches the same report that Claude read.
"""

import asyncio
from datetime import UTC, date, datetime
from typing import Any, Literal

from anthropic import beta_async_tool
from anthropic.lib.tools import BetaAsyncFunctionTool, ToolError
from botocore.exceptions import BotoCoreError, ClientError
from mcp.shared.exceptions import MCPError

from boond_partner_central.account_history import follow
from boond_partner_central.account_map import AccountMap, build_account_map
from boond_partner_central.account_report import render
from boond_partner_central.account_sources import Sources
from boond_partner_central.agent.tools import as_json
from boond_partner_central.boond_records import BoondReadError
from boond_partner_central.settings import Settings

READ_ERRORS = (BotoCoreError, ClientError, MCPError, BoondReadError)
"""Read failures while building the map (Boond, Partner Central, table)."""


def today() -> date:
    return datetime.now(UTC).date()


class AccountMaps:
    """Account map of the run, computed when first needed, then reused.

    ``record`` keeps the statuses in the table (``account_history``); a dry run does not.
    """

    def __init__(self, sources: Sources, settings: Settings, *, record: bool = False) -> None:
        self._record = record
        self._sources = sources
        self._settings = settings
        self._lock = asyncio.Lock()
        self._built: AccountMap | None = None

    async def get(self) -> AccountMap:
        async with self._lock:
            if self._built is None:
                found = await build_account_map(
                    self._sources, settings=self._settings, today=today()
                )
                self._built = await follow(self._sources, found, record=self._record)
            return self._built


def map_tools(maps: AccountMaps) -> list[BetaAsyncFunctionTool[Any]]:
    """Boond account map (read only)."""

    @beta_async_tool
    async def account_map(output: Literal["json", "markdown"] = "json") -> str:
        """Carte des comptes Boond : statut co-sell et prochaine action de chaque société.

        Statuts, du plus fort au plus faible (le premier qui s'applique l'emporte) :
        active_co_sell (opportunité ACE ouverte liée ou sûrement ce client),
        to_register (opportunité Boond « aws » ouverte non déclarée dans ACE),
        lead_to_work (lead Partner Central lié ou sûrement cette société, non refusé),
        account_to_activate (prospect croisé : compte client Partner Central qu'AWS
        juge prometteur, aws_reasons dit pourquoi), no_signal (opportunité Boond
        ouverte sans composante AWS). Périmètre : les sociétés avec un signal AWS
        ou une opportunité ouverte ; avec un flag de périmètre (scope), ses seules
        sociétés. unmapped compte les signaux sans société Boond du périmètre.
        enrichment_updates liste les notes d'enrichissement AWS des 7 derniers jours
        (premier enrichissement ou évolution), status_changes les changements de
        statut de la même période (before, after) ; since date le statut de chaque
        société. account_issues compte, par motif, les comptes clients Partner Central à
        vérifier : same_company (doublon probable dans Boond, non créé), aws_duplicate
        (à fusionner dans Partner Central), aws_unknown (inconnu d'AWS), different
        (valeurs différentes), out_of_scope, refused ; leur liste est dans le rapport
        markdown. Dans une synthèse, en donner seulement le nombre. La prochaine action
        est calculée par des règles fixes.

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
