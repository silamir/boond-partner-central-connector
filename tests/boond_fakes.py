"""Fake Boond Gateway for the validation queue (``boond_partner_central.review``).

Responses mimic the text of the Boond MCP server: ``[flag #2] | ACE à valider``, ``ID: 31``
when an action is created, ``Total: n action(s)`` then ``[action #31]`` in a search.
"""

import json
from typing import Any

from mcp.types import CallToolResult, TextContent

from boond_partner_central.mappings import Ref
from boond_partner_central.matching import normalize_name

FLAGS = {
    "ACE à valider": 2,
    "ACE validé": 4,
    "ACE refusé": 5,
    "DEMO": 3,
    "ACE à confirmer": 6,
    "ACE confirmé": 7,
}


def result(
    text: str, structured: dict[str, Any] | None = None, *, error: bool = False
) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content=structured,
        is_error=error,
    )


class FakeBoond:
    def __init__(self, flags: dict[str, int] | None = None) -> None:
        self.flags = dict(FLAGS if flags is None else flags)
        self.note_type_name = "Note"
        self.note_types = {"opportunity": 50, "contact": 60, "resource": 70}
        self.company_contacts: dict[str, list[str]] = {"7540": ["2999", "3000"]}
        self.actions: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.errors: dict[str, str] = {}
        self.structured_ids = False
        self.created_text: str | None = None
        self.tools = [
            {"id": "gcp", "isEnabled": True, "value": "Google Cloud"},
            {"id": "aws", "isEnabled": True, "value": "AWS"},
            {"id": "azure", "isEnabled": True, "value": "Azure"},
        ]
        self.states = [
            {"id": 28, "isEnabled": True, "value": "2a. Qualified lead (Piste qualifiée)"},
            {"id": 24, "isEnabled": True, "value": "5a. Sold (Vendu)"},
        ]
        self.currencies = [
            {"id": 0, "iso": "EUR", "isEnabled": True, "value": "Euro"},
            {"id": 1, "iso": "USD", "isEnabled": True, "value": "Dollar"},
            {"id": 3, "iso": "MAD", "isEnabled": True, "value": "Dirham"},
        ]
        self.company_managers: dict[str, str] = {}
        self.opportunities: dict[str, dict[str, Any]] = {}
        self.companies: dict[str, dict[str, Any]] = {}
        self.contacts: dict[str, dict[str, Any]] = {}
        self.relations: dict[str, dict[str, str]] = {}
        self.contact_company: dict[str, str] = {}
        self._next = 100

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> CallToolResult:
        assert name.startswith("boond___"), name
        tool = name.removeprefix("boond___")
        self.calls.append((tool, arguments))
        if tool in self.errors:
            message = self.errors[tool]
            if not message:
                return CallToolResult(content=[], is_error=True)
            return CallToolResult(content=[TextContent(type="text", text=message)], is_error=True)
        handled: CallToolResult = getattr(self, f"_{tool}")(arguments)
        return handled

    def tools_called(self) -> list[str]:
        return [tool for tool, _ in self.calls]

    def flags_on(self, action: Ref) -> set[int]:
        flags: set[int] = self.actions[action.id]["flags"]
        return flags

    def decide(
        self,
        action: Ref,
        flag: str,
        *,
        keep_pending: bool = False,
        replacing: str = "ACE à valider",
    ) -> None:
        """The salesperson's move: ``replacing`` replaced with ``flag``, or ``flag`` added."""
        flags = self.flags_on(action)
        if not keep_pending:
            flags.discard(self.flags[replacing])
        flags.add(self.flags[flag])

    def _boond_flags_search(self, arguments: dict[str, Any]) -> CallToolResult:
        lines = [f"[flag #{ident}] | {name}" for name, ident in self.flags.items()]
        return result("\n".join([f"Total: {len(lines)} drapeau(s)", "", *lines]))

    def _boond_companies_contacts(self, arguments: dict[str, Any]) -> CallToolResult:
        # Real format of a tab: the number of items, then a JSON array.
        contacts = self.company_contacts.get(arguments["id"], [])
        rows = [{"id": ident, "type": "contact", "attributes": {}} for ident in contacts]
        return result(f"{len(rows)} élément(s)\n\n{json.dumps(rows, indent=2)}")

    def _boond_flags_create(self, arguments: dict[str, Any]) -> CallToolResult:
        ident = max(self.flags.values(), default=0) + 1
        self.flags[arguments["name"]] = ident
        return result("✅ Drapeau créé.", {"id": str(ident), "type": "flag"})

    def opportunity(self, ident: int, title: str, *tools: str) -> Ref:
        """Boond opportunity, with its tools (dictionary IDs)."""
        self.opportunities[str(ident)] = {"title": title, "tools": list(tools)}
        return Ref.parse(f"boond#opportunity#{ident}")

    def open_opportunity(
        self,
        ident: int,
        title: str,
        *tools: str,
        company: int | None,
        state: int = 28,
        flags: tuple[int, ...] = (),
    ) -> Ref:
        """Open opportunity, attached to ``company``, for searches with ``fields``."""
        self.opportunities[str(ident)] = {
            "title": title,
            "tools": list(tools),
            "state": state,
            "company": None if company is None else str(company),
            "flags": list(flags),
        }
        if company is not None:
            self.relations[str(ident)] = {"company": str(company)}
        return Ref.parse(f"boond#opportunity#{ident}")

    def opportunity_details(
        self,
        ident: int,
        *,
        company: dict[str, Any] | None = None,
        contact: dict[str, Any] | None = None,
        **attributes: Any,
    ) -> None:
        """Full record of an opportunity, with its company and contact (JSON:API)."""
        self.opportunities.setdefault(str(ident), {"title": "", "tools": []}).update(attributes)
        relations: dict[str, str] = {}
        if company is not None:
            self.companies["7540"] = company
            relations["company"] = "7540"
        if contact is not None:
            self.contacts["2999"] = contact
            relations["contact"] = "2999"
        self.relations[str(ident)] = relations

    def _record(self, kind: str, ident: str, attributes: dict[str, Any] | None) -> CallToolResult:
        if attributes is None:
            return result(f"BoondManager API 404 : {kind} {ident} introuvable", error=True)
        data: dict[str, Any] = {"id": ident, "type": kind, "attributes": attributes}
        if kind == "opportunity":
            data["relationships"] = {
                name: {"data": {"id": target, "type": name}}
                for name, target in self.relations.get(ident, {}).items()
            }
        if kind == "company" and ident in self.company_managers:
            manager = {"id": self.company_managers[ident], "type": "resource"}
            data["relationships"] = {"mainManager": {"data": manager}}
        if kind == "contact" and ident in self.contact_company:
            company = {"id": self.contact_company[ident], "type": "company"}
            data["relationships"] = {"company": {"data": company}}
        return result(json.dumps({"data": data}, ensure_ascii=False, indent=2))

    def _boond_opportunities_information(self, arguments: dict[str, Any]) -> CallToolResult:
        ident = arguments["id"]
        return self._record("opportunity", ident, self.opportunities.get(ident))

    def _boond_companies_information(self, arguments: dict[str, Any]) -> CallToolResult:
        ident = arguments["id"]
        return self._record("company", ident, self.companies.get(ident))

    def _boond_contacts_information(self, arguments: dict[str, Any]) -> CallToolResult:
        ident = arguments["id"]
        return self._record("contact", ident, self.contacts.get(ident))

    def _projected_opportunities(self, arguments: dict[str, Any]) -> CallToolResult:
        """Search with ``fields``: ``[#id] | company: company#… | state: … | …``."""
        states, flags = arguments.get("opportunityStates"), arguments.get("flags")
        page, size = arguments.get("page", 1), arguments.get("pageSize", 30)
        ids = [
            i
            for i, o in sorted(self.opportunities.items(), key=lambda item: int(item[0]))
            if (states is None or o.get("state") in states)
            and (flags is None or set(flags) & set(o.get("flags", [])))
        ]
        if not ids:
            return result("Aucun(e) opportunité trouvé(e).")
        lines = []
        for i in ids[(page - 1) * size : page * size]:
            o = self.opportunities[i]
            company = f"company#{o['company']}" if o.get("company") else "null"
            manager = self.relations.get(i, {}).get("mainManager")
            lines.append(
                f"[#{i}] | company: {company} | state: {o.get('state')} | "
                f"tools: {json.dumps(o['tools'])} | "
                f"mainManager: {f'resource#{manager}' if manager else 'null'} | "
                f"title: {o['title']}"
            )
        return result("\n".join([f"Total: {len(ids)} opportunité(s)", "", *lines]))

    def _boond_opportunities_search(self, arguments: dict[str, Any]) -> CallToolResult:
        if arguments.get("fields") == ["mainManager", "agency"]:
            return self._perimeter("opportunity", self.opportunities, arguments)
        if "fields" in arguments:
            return self._projected_opportunities(arguments)
        wanted, states = set(arguments.get("tools", [])), arguments.get("opportunityStates", [])
        page, size = arguments.get("page", 1), arguments.get("pageSize", 30)
        ids = sorted(
            (
                i
                for i, o in self.opportunities.items()
                if (not wanted or wanted & set(o["tools"]))
                and ("opportunityStates" not in arguments or o.get("state") in states)
            ),
            key=int,
            reverse=True,
        )
        if not ids:
            return result("Aucun(e) opportunité trouvé(e).")
        chunk = ids[(page - 1) * size : page * size]
        lines = [
            f"[opportunity #{i}] | Statut: 9 | Titre: {self.opportunities[i]['title']}"
            for i in chunk
        ]
        return result("\n".join([f"Total: {len(ids)} opportunité(s)", "", *lines]))

    def _boond_application_dictionary(self, arguments: dict[str, Any]) -> CallToolResult:
        if arguments["dictionaryType"] == "setting.tool":
            return result(json.dumps(self.tools, indent=2))
        if arguments["dictionaryType"] == "setting.state.opportunity":
            return result(json.dumps(self.states, indent=2))
        if arguments["dictionaryType"] == "setting.currency":
            return result(json.dumps(self.currencies, indent=2))
        kind = arguments["dictionaryType"].removeprefix("setting.action.")
        items = [{"id": 1, "isEnabled": True, "types": [], "value": "Appel"}]
        if kind in self.note_types:
            items.append(
                {
                    "id": self.note_types[kind],
                    "isEnabled": True,
                    "types": [],
                    "value": self.note_type_name,
                }
            )
        return result(json.dumps(items, indent=2))

    def _boond_actions_create(self, arguments: dict[str, Any]) -> CallToolResult:
        ident = str(self._next)
        self._next += 1
        self.actions[ident] = {"arguments": arguments, "flags": set()}
        text = (
            self.created_text or f'✅ Action créée avec succès.\nID: {ident}\n\n{{"id": "{ident}"}}'
        )
        structured = {"id": ident, "type": "action"} if self.structured_ids else None
        return result(text, structured)

    def _boond_actions_get(self, arguments: dict[str, Any]) -> CallToolResult:
        ident = arguments["id"]
        action = self.actions.get(ident)
        if action is None:
            return result(f"BoondManager API 404 : action {ident} introuvable", error=True)
        attributes = {"text": action["arguments"]["text"]}
        # The MCP server's detail view: the record itself, without a "data" envelope.
        return result(json.dumps({"id": ident, "type": "action", "attributes": attributes}))

    def _boond_actions_update(self, arguments: dict[str, Any]) -> CallToolResult:
        self.actions[arguments["id"]]["arguments"]["text"] = arguments["text"]
        return result("✅ Action mise à jour.", {"id": arguments["id"], "type": "action"})

    def _boond_flags_attach(self, arguments: dict[str, Any]) -> CallToolResult:
        assert isinstance(arguments["flagId"], str), "la Gateway attend un identifiant texte"
        self.actions[arguments["id"]]["flags"].add(int(arguments["flagId"]))
        return result("✅ Drapeau posé.")

    def _boond_flags_detach(self, arguments: dict[str, Any]) -> CallToolResult:
        assert isinstance(arguments["flagId"], str), "la Gateway attend un identifiant texte"
        flags = self.actions[arguments["id"]]["flags"]
        flag = int(arguments["flagId"])
        if flag not in flags:  # Boond refuses to remove an absent flag
            return result(f"BoondManager API 404 : flag {flag} absent", error=True)
        flags.discard(flag)
        return result("✅ Drapeau retiré.")

    def _boond_actions_search(self, arguments: dict[str, Any]) -> CallToolResult:
        (flag,) = arguments["flags"]
        assert isinstance(flag, int), "la recherche attend des identifiants numériques"
        page, size = arguments["page"], arguments["pageSize"]
        ids = sorted(i for i, action in self.actions.items() if flag in action["flags"])
        if not ids:
            return result("Aucun(e) action trouvé(e).")
        chunk = ids[(page - 1) * size : page * size]
        lines = [f"[action #{ident}] | Note" for ident in chunk]
        return result("\n".join([f"Total: {len(ids)} action(s)", "", *lines]))

    # ---- Companies and contacts (leads) ----

    def company(self, ident: int, **attributes: Any) -> Ref:
        """Boond company (attributes of the "information" view)."""
        self.companies[str(ident)] = attributes
        return Ref.parse(f"boond#company#{ident}")

    def contact(self, ident: int, company: int, **attributes: Any) -> Ref:
        """Boond contact attached to ``company``."""
        self.contacts[str(ident)] = attributes
        self.contact_company[str(ident)] = str(company)
        self.company_contacts.setdefault(str(company), []).append(str(ident))
        return Ref.parse(f"boond#contact#{ident}")

    def _rows(self, kind: str, ids: list[str], label: Any) -> CallToolResult:
        if not ids:
            return result(f"Aucun(e) {kind} trouvé(e).")
        lines = [f"[{kind} #{ident}] {label(ident)}" for ident in ids]
        return result("\n".join([f"Total: {len(ids)} {kind}(s)", "", *lines]))

    def _perimeter(
        self, kind: str, records: dict[str, Any], arguments: dict[str, Any]
    ) -> CallToolResult:
        """Search by scope. Like Boond, a filter whose IDs are all unknown is ignored."""
        ids = sorted(records, key=int)
        for name, relation in (("perimeterManagers", "manager"), ("perimeterAgencies", "agency")):
            wanted = set(arguments.get(name, []))
            kept = [i for i in ids if records[i].get(relation) in wanted]
            ids = kept if any(r.get(relation) in wanted for r in records.values()) else ids
        if "flags" in arguments:
            ids = [i for i in ids if set(arguments["flags"]) & set(records[i].get("flags", []))]
        page, size = arguments["page"], arguments["pageSize"]
        lines = []
        for i in ids[(page - 1) * size : page * size]:
            manager, agency = records[i].get("manager"), records[i].get("agency")
            lines.append(
                f"[#{i}] | mainManager: {f'resource#{manager}' if manager else 'null'} | "
                f"agency: {f'agency#{agency}' if agency else 'null'}"
            )
        return result("\n".join([f"Total: {len(ids)} {kind}(s)", "", *lines]))

    def _boond_companies_search(self, arguments: dict[str, Any]) -> CallToolResult:
        if arguments.get("fields") == ["mainManager", "agency"]:
            return self._perimeter("company", self.companies, arguments)
        if "states" in arguments:
            return self._companies_in_states(arguments)
        if "flags" in arguments:
            wanted = set(arguments["flags"])
            ids = [i for i, c in self.companies.items() if wanted & set(c.get("flags", []))]
            if not ids:
                return result("Aucun(e) company trouvé(e).")
            lines = [f"[#{i}] | name: {self.companies[i]['name']}" for i in ids]
            return result("\n".join([f"Total: {len(ids)} company(s)", "", *lines]))
        keywords = arguments["keywords"].lower()
        if arguments.get("keywordsType") == "emails":
            ids = [i for i, c in self.companies.items() if keywords in str(c.get("email1", ""))]
        else:
            ids = [i for i, c in self.companies.items() if keywords in normalize_name(c["name"])]
        return self._rows("company", ids, lambda i: self.companies[i]["name"])

    def _companies_in_states(self, arguments: dict[str, Any]) -> CallToolResult:
        """Projected search by state (and flag), one page: ``[#id] | name: …`` rows."""
        states, flags = set(arguments["states"]), set(arguments.get("flags", []))
        ids = [
            i
            for i, c in self.companies.items()
            if c.get("state") in states and (not flags or flags & set(c.get("flags", [])))
        ]
        if not ids:
            return result("Aucun(e) company trouvé(e).")
        page, size = arguments["page"], arguments["pageSize"]
        chunk = ids[(page - 1) * size : page * size]
        lines = []
        for i in chunk:
            values = [f"{f}: {self.companies[i].get(f, 'null')}" for f in arguments["fields"]]
            lines.append(" | ".join([f"[#{i}]", *values]))
        return result("\n".join([f"Total: {len(ids)} company(s)", "", *lines]))

    def _boond_contacts_search(self, arguments: dict[str, Any]) -> CallToolResult:
        keywords = arguments["keywords"].lower()
        if arguments.get("keywordsType") == "fullName":
            last, first = keywords.split("#")
            ids = [
                i
                for i, c in self.contacts.items()
                if (c.get("lastName", "").lower(), c.get("firstName", "").lower()) == (last, first)
            ]
        else:
            ids = [i for i, c in self.contacts.items() if keywords in c.get("email1", "").lower()]
        return self._rows(
            "contact",
            ids,
            lambda i: f"{self.contacts[i]['firstName']} {self.contacts[i]['lastName']}",
        )

    def _created(self) -> str:
        ident = str(self._next)
        self._next += 1
        return ident

    def _boond_companies_create(self, arguments: dict[str, Any]) -> CallToolResult:
        ident = self._created()
        self.companies[ident] = {
            "name": arguments["name"],
            "website": arguments.get("website", ""),
            "town": arguments.get("city", ""),
            "country": arguments.get("country", ""),
            "created": arguments,
        }
        return result(f"✅ Société créée avec succès.\nID: {ident}")

    def _boond_contacts_create(self, arguments: dict[str, Any]) -> CallToolResult:
        ident = self._created()
        self.contacts[ident] = {
            "firstName": arguments["firstName"],
            "lastName": arguments["lastName"],
            "email1": arguments.get("email1", ""),
            "function": arguments.get("title", ""),
            "created": arguments,
        }
        self.contact_company[ident] = arguments["companyId"]
        return result(
            f"✅ Contact créé avec succès.\nID: {ident}", {"id": ident, "type": "contact"}
        )
