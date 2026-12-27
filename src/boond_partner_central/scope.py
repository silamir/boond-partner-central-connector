"""Scope of the proposals: which Boond records may receive one (``Settings.scope``).

A salesperson only decides on what the agent proposes, so restricting the agent to a few
managers, agencies or a flag is done here, before anything is proposed. The scope applies to
the proposals that start from a Boond record: ACE declarations, matches and pipeline fixes. An
opportunity is judged on its own manager, agency and flags, a company on its own as well. A
lead has no Boond record yet: it is out of reach of the scope.

Boond silently ignores a ``perimeter*`` filter with an unknown ID and returns every record, so
the manager and the agency of each row are checked again here. A first page where no row matches
means that the filter was ignored: the scope is then an error, never the whole base.
"""

import asyncio
import re
from dataclasses import dataclass, field
from typing import Any, Final

from boond_partner_central.boond_records import BoondReadError, call, flag_id
from boond_partner_central.mappings import Ref, System, boond
from boond_partner_central.review_queue import ToolCaller
from boond_partner_central.settings import Scope

SEARCHES: Final = {
    "opportunity": "boond_opportunities_search",
    "company": "boond_companies_search",
}
"""Kinds of Boond records that have a scope, with their search tool."""
PAGE_SIZE: Final = 500
MAX_PAGES: Final = 100

_ROW: Final = re.compile(r"^\[(?:[a-z]+ )?#(\d+)\](.*)$", re.MULTILINE)
_MANAGER: Final = re.compile(r"\| mainManager: resource#(\d+)")
_AGENCY: Final = re.compile(r"\| agency: agency#(\d+)")
_TOTAL: Final = re.compile(r"Total: (\d+)")


def _among(found: re.Match[str] | None, wanted: tuple[int, ...]) -> bool:
    return not wanted or (found is not None and int(found.group(1)) in wanted)


@dataclass
class Perimeter:
    """The records in ``scope``, read once per kind."""

    client: ToolCaller
    scope: Scope
    _records: dict[str, frozenset[Ref]] = field(default_factory=dict, init=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)

    async def contains(self, ref: Ref) -> bool:
        """Whether a proposal may start from ``ref``; always, with no scope or for a lead."""
        if not self.scope or ref.system is not System.BOOND or ref.kind not in SEARCHES:
            return True
        async with self._lock:
            if ref.kind not in self._records:
                self._records[ref.kind] = await self._read(ref.kind)
        return ref in self._records[ref.kind]

    async def _query(self) -> dict[str, Any]:
        query: dict[str, Any] = {"fields": ["mainManager", "agency"], "pageSize": PAGE_SIZE}
        if self.scope.managers:
            query["perimeterManagers"] = list(self.scope.managers)
        if self.scope.agencies:
            query["perimeterAgencies"] = list(self.scope.agencies)
        if self.scope.managers and self.scope.agencies:
            query["narrowPerimeter"] = True
        if self.scope.flag:
            query["flags"] = [await flag_id(self.client, self.scope.flag)]
        return query

    async def _read(self, kind: str) -> frozenset[Ref]:
        query, tool = await self._query(), SEARCHES[kind]
        found: set[Ref] = set()
        read = 0
        for page in range(1, MAX_PAGES + 1):
            text = await call(self.client, tool, {**query, "page": page})
            rows = _ROW.findall(text)
            read += len(rows)
            found.update(boond(kind, ident) for ident, rest in rows if self._matches(rest))
            if rows and not found:
                raise BoondReadError(
                    f"{tool} : filtre de périmètre ignoré par Boond, vérifier les identifiants "
                    "de responsables et d'agences"
                )
            total = _TOTAL.search(text)
            if len(rows) < PAGE_SIZE or total is None or read >= int(total.group(1)):
                return frozenset(found)
        raise BoondReadError(f"{tool} : périmètre trop large pour être lu en entier")

    def _matches(self, row: str) -> bool:
        return _among(_MANAGER.search(row), self.scope.managers) and _among(
            _AGENCY.search(row), self.scope.agencies
        )
