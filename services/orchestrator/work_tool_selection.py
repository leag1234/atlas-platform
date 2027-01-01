"""REQ-PROJ-05: deterministic, per-turn Work declarations within gateway capacity.

Two tools are always available: plan and group switching.
Documents cover reading/comparing/converting and publishing;
spreadsheets/presentations include command-based inspection; code covers
repository scratch edits/tests; files covers discovery/organization.
Switching only changes discovery on the next model step; it grants no authority.
All execution still passes the scoped broker and worker checks.

The declarations follow what the turn must call to deliver: in a group that
builds files, the delivery tools are always declared (and the tools that use the
file while it is pending); the rest of the group and the extras fill the
gateway's capacity, and yield their slots first when the list would not fit.
What is declared is what may run: a tool the model was not shown is refused with
the declared tools of its group (ATLAS_DELIVERY_TOOLS_DECLARED=0 restores the
earlier five-slot cut, where any tool of the current group could run).
"""

import os
import re
from collections.abc import Callable
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from services.orchestrator import waits_for_person
from services.orchestrator.code_tools import declarations

Group = Literal[
    "documents",
    "spreadsheets",
    "presentations",
    "code",
    "files",
    "research",
    "remote",
]
# request_approval is not offered: no tool takes the approval it returns, and
# what needs one asks for it by itself (a publication over a file, the save of
# the turn's files, a forge or a machine action). Offered at every step, it was
# only called with arguments it refuses, again and again (production
# 2026-12-30).
CORE = ("update_plan", "switch_tool_group")
# The gateway accepts at most this many tool declarations per step
# (model-gateway agent_provider.AgentRequest.tools).
GATEWAY_CAPACITY = 16
# The tools that hand the person their file: never yielded in a group that
# builds files.
DELIVERY = ("publish_document", "build_office_file")
# The extra of a scheduled run, which publishes its file: never yielded either.
SCHEDULED_DELIVERY = "publish_scheduled_file"
# Group tools that help without delivering: the first to yield a slot once the
# extras have yielded theirs. The other group tools then yield from the end of
# the group, whose order lists the essential tools first.
YIELD_FIRST = ("compare_documents", "convert_document")
# Owner rule (2026-12-27): a capability available for one scenario is findable
# and usable for any other; a group presents tools in batches (the gateway's
# 16 declarations), it never withholds one. Publication (images included) and
# pictures are added "for reach" to the groups that do not centre on them
# (WorkToolSelection.reach): declared while there is room, they yield before
# the extras, and are kept when they are the focus (or, for a delivery tool,
# while the file is pending).
GROUPS: dict[str, tuple[str, ...]] = {
    # The user's own machines are set up in the conversation, so their tools sit
    # with the commands that use them (owner decision 2026-11-11).
    "remote": (
        "list_targets",
        "remote_run",
        "remote_status",
        "remote_fetch",
        "machine_add",
        "machine_verify",
        "machine_list",
        "machine_change",
        "machine_forget",
    ),
    "documents": (
        "read_file",
        "read_document",
        "compare_documents",
        "convert_document",
        "publish_document",
    ),
    "spreadsheets": (
        "read_file",
        "read_document",
        "convert_document",
        "run_command",
        # A file built by a script (openpyxl, python-pptx) needs the script:
        # without write_file here, and no group change allowed while the file
        # is pending, a turn that took the script route called write_file
        # until the loop stopped it (staging 364, a workbook of linked sheets).
        "write_file",
        "publish_document",
    ),
    "presentations": (
        "read_file",
        "read_document",
        "convert_document",
        "run_command",
        # A file built by a script (openpyxl, python-pptx) needs the script:
        # without write_file here, and no group change allowed while the file
        # is pending, a turn that took the script route called write_file
        # until the loop stopped it (staging 364, a workbook of linked sheets).
        "write_file",
        "publish_document",
    ),
    "code": (
        "edit_file",
        "run_command",
        "remote_run",
        "remote_status",
        "forge_action",
        "read_file",
        "write_file",
        "search",
    ),
    "files": ("list_dir", "read_file", "search", "write_file", "organize_files"),
    "research": ("web_search", "web_fetch"),
}
PATTERNS = {
    "remote": r"\b(remote|target|runner|build server|serveurs?|servers?|ssh|vps|registered machine|(?:my|mon|ma|mes) machines?)\b",
    "presentations": r"\b(pptx|slides?|presentation|presentacion|prasentation|diaporama)\b",
    "spreadsheets": r"\b(xlsx|csv|spreadsheet|workbook|excel|tableur|tabellen|foglio|hoja)\b",
    "documents": r"\b(docx|pdf|markdown|(?<![\w./\\-])md|(?<![\w./\\-])txt|word|documents?|documento|memo|report|rapport|bericht|informe|relazione)\b",
    "code": r"\b(code|repository|repo|git|bug|function|python|javascript|fonction|codigo)\b",
    "files": r"\b(files?|folder|organize|move|rename|fichiers?|dossier|dateien|archivos?)\b",
    "research": r"\b(web|internet|online|search|fetch|browse|recherche|rechercher|chercher|recherche web|buscar|busca|buscar en la web|suche|suchen|im web)\b",
}
# Strong code signals win over file-type words (csv, folder): a request to run
# python3, pip or the unit tests is a code task even when it names a CSV file.
CODE_SIGNALS = (
    r"\b(python\d*(?:\.\d+)?|pip3?|pytest|unittest|npm|npx|yarn|pnpm|nodejs|node|cargo"
    r"|bash|shell|unit ?tests?|tests? unitaires?|compiler?|compile[sd]?|refactor\w*"
    r"|commit|pull request|git)\b"
)
# A requested file name such as notes.md selects documents only when nothing else matched and there is no repository.
DOCUMENT_EXTENSION = r"\.(?:md|txt)\b"
SOURCE_SUFFIXES = {
    "py",
    "js",
    "ts",
    "tsx",
    "jsx",
    "go",
    "rs",
    "java",
    "c",
    "cpp",
    "sh",
}
OFFICE_FORMATS = {"pptx", "pdf", "docx", "xlsx"}


def delivery_tools_declared() -> bool:
    """Whether the declarations keep the delivery tools and coincide with what
    may run. In the documents, spreadsheets and presentations groups the
    five-slot cut left publish_document and build_office_file undeclared while
    a tool of the current group could still run: the model called them blind,
    with the fields of the other tool, and the harness told it to call a tool it
    had never been shown (staging 2026-12-26: 141 refused publications against
    119 accepted)."""
    return os.environ.get("ATLAS_DELIVERY_TOOLS_DECLARED", "1") != "0"


class ToolSelectionError(ValueError):
    def __init__(self, reason: str, **result: Any) -> None:
        super().__init__(
            "No remote targets available: " + reason
            if result.get("error") == "remote_unavailable"
            else reason
        )
        self.result = dict(result, reason=reason)


class Switch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    group: str
    focus: str | None = None


def office_format_requested(question: str) -> bool:
    from services.orchestrator.file_content import requested_formats

    from packages.work_intent import named_office_format

    return (
        bool(set(requested_formats(question)) & OFFICE_FORMATS)
        or named_office_format(question) is not None
    )


def code_context(
    question: str, files: list[dict[str, Any]], repository: bool = False
) -> bool:
    import unicodedata

    if repository:
        return True
    if any(
        str(file.get("relative_path", "")).lower().rsplit(".", 1)[-1] in SOURCE_SUFFIXES
        for file in files
    ):
        return True
    text = "".join(
        character
        for character in unicodedata.normalize("NFKD", question.lower())
        if not unicodedata.combining(character)
    )
    if re.search(CODE_SIGNALS, text):
        return True
    return any(
        token.rsplit(".", 1)[-1] in SOURCE_SUFFIXES
        for token in re.split(r"[^\w.]+", text)
        if "." in token
    )


def select_group(
    question: str, files: list[dict[str, Any]], repository: bool = False
) -> str:
    import unicodedata

    text = "".join(
        c
        for c in unicodedata.normalize("NFKD", question.lower())
        if not unicodedata.combining(c)
    )
    if code_context(text, files, repository) and not office_format_requested(text):
        return "code"
    for group, pattern in PATTERNS.items():
        if re.search(pattern, text):
            return group
    if not repository and re.search(DOCUMENT_EXTENSION, text):
        return "documents"
    suffixes = {
        str(f.get("relative_path", "")).lower().rsplit(".", 1)[-1] for f in files
    }
    mimes = {str(f.get("mime", "")) for f in files}
    if (
        suffixes & {"xlsx", "csv"}
        or "text/csv" in mimes
        or any("spreadsheet" in m for m in mimes)
    ):
        return "spreadsheets"
    if "pptx" in suffixes or any("presentation" in m for m in mimes):
        return "presentations"
    if suffixes & SOURCE_SUFFIXES:
        return "code"
    if suffixes & {"docx", "pdf", "md", "txt", "html"} or any(
        m.startswith("text/") for m in mimes
    ):
        return "documents"
    return "code" if repository else "files"


class WorkToolSelection:
    def __init__(self, group: str) -> None:
        if group not in GROUPS:
            raise ValueError("Unknown Work tool group")
        self.groups = dict(GROUPS)
        from services.orchestrator.work_machine_tools import relay_enabled

        from services.orchestrator import connector_tools
        from services.orchestrator.connectors import SETTINGS

        # The turn's connectors (add_connectors): their tools stand beside the
        # tools of any group, within their own allowance.
        self.connectors: Any = None
        if relay_enabled():
            # The user's own computer, connected through the Atlas relay.
            self.groups["remote"] = (
                *self.groups["remote"],
                "machine_connect",
                "remote_write_file",
            )
        if connector_tools.enabled():
            # The user's own MCP servers have their own group: the remote group
            # with a connected computer already fills the gateway's 16 tools.
            self.groups[SETTINGS] = connector_tools.NAMES
        from services.orchestrator.work_pictures import enabled as pictures_enabled

        # The tools a group offers for reach, by group (reach()).
        self.reachable: dict[str, set[str]] = {}
        pictures = pictures_enabled()
        if pictures:
            # A document that shows pictures draws them first (work_pictures.py).
            for name in ("documents", "presentations"):
                self.groups[name] = (*self.groups[name], "make_pictures")
        from services.orchestrator import office_build

        if office_build.enabled():
            # The office engine builds a file from a script (office_build.py). It
            # serves workbooks (computed values cached at build); decks and
            # documents are published from content, the route the model uses
            # reliably. Declared in every office group (#371), it drew presentation
            # turns into dozens of script errors and no file (staging 382: 2 of 3
            # decks from a project file failed), so it stays with spreadsheets.
            for name in ("spreadsheets",):
                tools = self.groups[name]
                at = tools.index("publish_document") + 1
                self.groups[name] = (*tools[:at], "build_office_file", *tools[at:])
            # From the code group too: a turn that went there to write a script
            # called it and was refused as not selected (staging 369).
            self.groups["code"] = (*self.groups["code"], "build_office_file")
        self.remote_enabled = group == "remote"
        # Web tools join only when the Work turn has web access (never in strict privacy).
        self.research_enabled = group == "research"
        self.group = group
        self.pending: str | None = None
        # Set by the Work turn: true while the request asks for a file that was not produced yet.
        self.deliverable_pending: Callable[[], bool] | None = None
        # The publishing group a research visit came from: the visit returns there.
        self.research_origin: str | None = None
        self.focus: str | None = None
        self.pending_focus: str | None = None
        self.verified = False
        self.reopen_enabled = False
        self.memory_enabled = False
        self.skills_enabled = False
        self.schedules_enabled = False
        # Whether the turn may end by waiting for the person (waits_for_person.py).
        self.waiting_enabled = False
        self.scheduled_publication = False
        # The names of the last declarations: a call issued in that step may run
        # even when the state changed before it executes.
        self.shown: tuple[str, ...] = ()
        self.catalog = {
            str(t["function"]["name"]): t
            for t in declarations(scoped=True)
            if isinstance(t["function"], dict)
        }
        from services.orchestrator.tools import declarations as chat_declarations

        self.catalog.update(
            {
                str(t["function"]["name"]): t
                for t in chat_declarations()
                if isinstance(t["function"], dict)
                and t["function"]["name"] in {"web_search", "web_fetch"}
            }
        )
        from services.orchestrator import use_evidence

        # A deliverable is used the way the person will before it is published
        # (use_evidence.py): every group that makes files offers the
        # instruments that use one and the commands, kept in the declarations
        # while the file is pending (names).
        self.use_names: tuple[str, ...] = ()
        if use_evidence.enabled():
            self.use_names = (*use_evidence.USE_TOOLS, "run_command")
            for name in list(self.groups):
                if self.builds_files(name):
                    tools = self.groups[name]
                    self.groups[name] = (
                        *tools,
                        *(
                            tool
                            for tool in self.use_names
                            if tool not in tools and tool in self.catalog
                        ),
                    )
        for name in list(self.groups):
            if "write_file" not in self.groups[name]:
                continue
            # A group that writes files delivers them, images included
            # (image_deliverables.py), and draws the pictures they show.
            self.reach(name, "publish_document")
            if pictures:
                self.reach(name, "make_pictures")
        switch_schema = Switch.model_json_schema()
        switch_schema["properties"]["group"]["enum"] = [
            g for g in self.groups if g not in {"remote", "research"}
        ]
        from packages.tool_results import declaration

        self.catalog["reopen_result"] = declaration()
        self.catalog[waits_for_person.NAME] = waits_for_person.declaration()
        from packages.project_memory_tool import declaration as memory_declaration

        self.catalog["project_memory"] = memory_declaration()
        self.catalog["switch_tool_group"] = dict(
            type="function",
            function=dict(
                name="switch_tool_group",
                description="Select tools for the next step. Valid groups: documents (read/compare/convert/publish), spreadsheets or presentations (read/convert/commands/publish), code (read/search/edit/write/run_command), files (list/read/search/write/organize). Keeps plan and reopen_result tools. Supply optional focus with any tool from the selected group to bring it into the four available group slots. Does not grant permissions.",
                parameters=switch_schema,
            ),
        )
        if delivery_tools_declared():
            switch = self.catalog["switch_tool_group"]["function"]
            if isinstance(switch, dict):
                switch["description"] = switch["description"].replace(
                    "to bring it into the four available group slots",
                    "to keep it declared when the list is full",
                    1,
                )
        reach = self.catalog["switch_tool_group"]["function"]
        # Said with the declarations that keep what may run (the earlier
        # five-slot cut, ATLAS_DELIVERY_TOOLS_DECLARED=0, keeps its wording).
        if isinstance(reach, dict) and delivery_tools_declared():
            reach["description"] += (
                " Every group that writes or publishes files also publishes "
                "them, images included (publish_document)"
                + (" and draws pictures (make_pictures)" if pictures else "")
                + "; a tool of a group that is not declared in this step is "
                "declared by switching to that group with the tool as focus."
            )
        if SETTINGS in self.groups:
            switch = self.catalog["switch_tool_group"]["function"]
            if isinstance(switch, dict):
                switch["description"] = switch["description"].replace(
                    "files (list/read/search/write/organize)",
                    "files (list/read/search/write/organize), connector_settings (only to add, list, change or forget one of the user's own MCP servers; the tools of a connected server are in no group: they stand beside every group)",
                    1,
                )

        if self.remote_enabled:
            self.enable_remote()
        if self.research_enabled:
            self.enable_research()

    def reach(self, group: str, tool: str) -> None:
        """Offer tool in group for reach, when the group lacks it."""
        if tool in self.groups[group]:
            return
        self.groups[group] = (*self.groups[group], tool)
        self.reachable.setdefault(group, set()).add(tool)

    def offered_groups(self) -> list[str]:
        return [
            g
            for g in self.groups
            if (g != "remote" or self.remote_enabled)
            and (g != "research" or self.research_enabled)
        ]

    def enable_research(self) -> None:
        if "research" not in self.groups:
            return
        switch = self.catalog["switch_tool_group"]["function"]
        if not isinstance(switch, dict):
            raise ValueError("Invalid switch declaration")
        if not self.research_enabled or "research (" not in switch["description"]:
            switch["description"] = switch["description"].replace(
                ". Keeps plan", ", research (web search/fetch). Keeps plan", 1
            )
        self.research_enabled = True
        switch["parameters"]["properties"]["group"]["enum"] = self.offered_groups()

    def enable_remote(self) -> None:
        self.remote_enabled = True
        switch = self.catalog["switch_tool_group"]["function"]
        if not isinstance(switch, dict):
            raise ValueError("Invalid switch declaration")
        switch["parameters"]["properties"]["group"]["enum"] = self.offered_groups()
        if "remote (" not in switch["description"]:
            switch["description"] = switch["description"].replace(
                "files (list/read/search/write/organize)",
                "files (list/read/search/write/organize), remote (the user's own machines over SSH: add/verify/list/change/forget; list targets/run/status/fetch on a verified or granted machine)",
                1,
            )

    def add_connectors(self, selection: Any) -> None:
        """The tools of the turn's connectors, declared beside any group."""
        from services.orchestrator.connectors import SETTINGS

        selection.reserve(self.catalog)
        selection.settings_group = SETTINGS if SETTINGS in self.groups else None
        self.connectors = selection

    def disable_research(self) -> None:
        self.research_enabled = False
        self.groups.pop("research", None)
        switch = self.catalog["switch_tool_group"]["function"]
        if not isinstance(switch, dict):
            raise ValueError("Invalid switch declaration")
        switch["parameters"]["properties"]["group"]["enum"] = self.offered_groups()
        if self.group == "research":
            self.group = "files"
            self.focus = None

    def spend(self, tool: str) -> str:
        """A research tool used as often as one turn may: it is no longer
        declared, and the group that makes the file is back once no research tool
        is left. Returns what to do next."""
        back = self.research_origin
        left = tuple(name for name in self.groups.get("research", ()) if name != tool)
        if left:
            self.groups["research"] = left
            self.focus = None if self.focus == tool else self.focus
            self.pending_focus = (
                None if self.pending_focus == tool else self.pending_focus
            )
        elif "research" in self.groups:
            if self.pending == "research":
                self.pending = self.pending_focus = None
            inside = self.group == "research"
            self.disable_research()
            if inside and back is not None:
                self.group = back
        return (
            (f"{', '.join(left)} still runs in the research group. " if left else "")
            + "Go on with the work: "
            + (
                f"switch to the {back} group and make the file. "
                if back is not None
                else "switch to the group it needs. "
            )
            + "Give as checked, with its source, only what a result of this turn "
            "contains; say in the file and in your answer what could not be checked."
        )

    @property
    def names(self) -> tuple[str, ...]:
        return self.selected(self.group, self.focus)

    def selected(self, group_name: str, focus: str | None) -> tuple[str, ...]:
        """The declarations of a step in group_name with focus."""
        group = self.groups[group_name]
        # Memory consumes another declaration slot. Keep document read/publish
        # reachable there while preserving the catalog order for older sessions.
        if self.memory_enabled and group_name in {
            "documents",
            "spreadsheets",
            "presentations",
        }:
            primary = (
                "read_document",
                "publish_document",
                *(("build_office_file",) if "build_office_file" in group else ()),
                "read_file" if group_name == "documents" else "run_command",
            )
            group = (*primary, *(name for name in group if name not in primary))
        if focus in group:
            group = (focus, *(name for name in group if name != focus))
        if group_name == "code" and self.verified:
            group = (
                "forge_action",
                *(name for name in group if name != "forge_action"),
            )
        extra: tuple[str, ...] = ()
        if self.waiting_enabled:
            extra += (waits_for_person.NAME,)
        if self.reopen_enabled:
            extra += ("reopen_result",)
        if self.memory_enabled:
            extra += ("project_memory",)
        if self.skills_enabled:
            extra += ("load_skill",)
        if self.schedules_enabled:
            extra += ("propose_scheduled_task",)
        if self.scheduled_publication:
            extra += ("publish_scheduled_file",)
        pending = self.deliverable_pending is not None and self.deliverable_pending()
        if delivery_tools_declared():
            return self.within_capacity(group_name, group, extra, focus, pending)
        # Code and remote keep their whole group: at most 4 extras (schedules and
        # scheduled publication never meet) keep both within 16 declarations.
        selected_group = (
            group if group_name in {"code", "remote"} else group[: 5 - len(extra)]
        )
        if pending:
            # The tools that use the file are how its publication is accepted
            # (use_evidence.py): never cut while it is pending.
            selected_group = (
                *selected_group,
                *(
                    name
                    for name in self.use_names
                    if name in group and name not in selected_group
                ),
            )
        # The remote group with a connected computer has twelve tools: the
        # extras that do not fit leave first (reopen_result stays longest).
        while len(CORE) + len(extra) + len(selected_group) > 16 and extra:
            extra = extra[:-1]
        names = (*CORE, *extra, *selected_group)
        if len(names) > 16:
            raise ValueError("Work tool selection exceeds the gateway capacity")
        return names

    def within_capacity(
        self,
        group_name: str,
        group: tuple[str, ...],
        extra: tuple[str, ...],
        focus: str | None,
        pending: bool,
    ) -> tuple[str, ...]:
        """The whole group and the extras, within the gateway capacity.

        Kept whatever the room: the delivery tools of a group that builds files,
        the tools that use the file while it is pending (the harness names them
        as the next call: work_delivery.next_call), and the focus. When the list
        does not fit, the tools offered for reach yield first (reach: kept as
        the focus, and a delivery tool while the file is pending), then the
        extras (the last one first, a scheduled publication never), then
        YIELD_FIRST, then the other group tools from the end of the group.
        """
        reachable = getattr(self, "reachable", {}).get(group_name, set())
        kept = {
            name
            for name in group
            if name in DELIVERY and (name not in reachable or pending)
        }
        if not self.builds_files(group_name):
            kept = set()
        if pending:
            kept |= {name for name in self.use_names if name in group}
        if focus in group:
            kept.add(str(focus))
        selected = list(group)
        extras = list(extra)
        while len(CORE) + len(extras) + len(selected) > GATEWAY_CAPACITY:
            offered = [
                name for name in selected if name in reachable and name not in kept
            ]
            if offered:
                # Declared again by a switch with it as focus (reach).
                selected.remove(offered[-1])
                continue
            yielding_extras = [name for name in extras if name != SCHEDULED_DELIVERY]
            if yielding_extras:
                extras.remove(yielding_extras[-1])
                continue
            yielding = [
                *(name for name in YIELD_FIRST if name in selected),
                *(name for name in reversed(selected) if name not in YIELD_FIRST),
            ]
            yielding = [name for name in yielding if name not in kept]
            if not yielding:
                raise ValueError("Work tool selection exceeds the gateway capacity")
            selected.remove(yielding[0])
        return (*CORE, *extras, *selected)

    def allows(self, name: str) -> bool:
        """Whether a call may run: a tool the model was shown.

        With ATLAS_DELIVERY_TOOLS_DECLARED=0, any tool of the current group may
        run too, as before: the declarations of an office group were cut to five
        and a tool left out of them (write_file, for a workbook built by a
        script) was refused as not selected (staging 365). That let the model
        call publish_document and build_office_file without their schema."""
        if self.connectors is not None and self.connectors.answers(name):
            # Its own allowance: a tool listed but not loaded yet is loaded.
            return True
        if not delivery_tools_declared():
            return name in self.names or name in self.groups.get(self.group, ())
        return name in self.names or name in self.shown

    def refusal(self, name: str) -> dict[str, Any]:
        """The result of a call to a tool that may not run in this step: the
        declared tools of the current group, and how to reach the tool."""
        if not delivery_tools_declared():
            return {
                "error": "tool_not_selected",
                "group": self.group,
                "next_step": "Use switch_tool_group to select the required tools",
            }
        group_tools = self.groups.get(self.group, ())
        declared = [tool for tool in self.names if tool in group_tools]
        offering = [g for g in self.offered_groups() if name in self.groups[g]]
        if self.group in offering:
            next_step = (
                f"{name} belongs to the {self.group} group but is not declared in "
                f"this step. Call switch_tool_group with group {self.group} and "
                f"focus {name} to declare it, or use one of declared_tools."
            )
        elif offering:
            next_step = (
                f"{name} is not in the {self.group} group. Use one of "
                f"declared_tools, or call switch_tool_group with one of the groups "
                f"that offer it ({', '.join(offering)})."
            )
        else:
            next_step = (
                f"{name} is not available in this turn. Use one of declared_tools."
            )
        return {
            "error": "tool_not_selected",
            "tool": name,
            "group": self.group,
            "declared_tools": declared,
            "next_step": next_step,
        }

    def declarations(self) -> list[dict[str, object]]:
        # The model asks for declarations at the next dispatch. Already-issued
        # calls in the current batch retain the group they were offered.
        if self.pending is not None:
            self.group, self.pending = self.pending, None
            self.focus, self.pending_focus = self.pending_focus, None
        self.shown = self.names
        own = [self.catalog[name] for name in self.shown]
        if self.connectors is None:
            return own
        return [*own, *self.connectors.declarations()]

    def own_tools(self, group: str) -> tuple[str, ...]:
        """A group's tools without those it offers only for reach."""
        offered = getattr(self, "reachable", {}).get(group, set())
        return tuple(name for name in self.groups.get(group, ()) if name not in offered)

    def builds_files(self, group: str) -> bool:
        """Whether a group can produce the pending file: it publishes one, or it
        writes and runs a script whose office file is saved to the project
        (work_save.office_preview). The script route was refused while a file
        was pending, and the turn repeated the switch until it was stopped
        (production 368, a budget workbook). Judged on the group's own tools:
        the publication a group offers for reach (the files group) delivers a
        file from there, while a pending file still keeps the turn in a group
        made to build it."""
        tools = self.own_tools(group)
        return "publish_document" in tools or (
            "write_file" in tools and "run_command" in tools
        )

    def switch(self, arguments: str) -> dict[str, Any]:
        selected = Switch.model_validate_json(arguments)
        if selected.group not in self.groups:
            raise ValueError("Unknown Work tool group")
        if selected.group == "remote" and not self.remote_enabled:
            raise ToolSelectionError(
                "no granted target for this project",
                error="remote_unavailable",
                next_step="Tell the user that no machine is available in this turn: they can ask in a new message to add their own machine (its address and account), or an administrator can grant a target to this project.",
            )
        if (
            selected.focus is not None
            and selected.focus not in self.groups[selected.group]
        ):
            raise ToolSelectionError(
                "focus must name a tool in the selected group",
                error="invalid_tool_focus",
                group=selected.group,
                allowed_groups=self.offered_groups(),
                allowed_tools=list(self.groups[selected.group]),
                next_step=(
                    "Use one of allowed_tools as focus, or omit focus. "
                    "To run code, switch to group code; to publish a file, "
                    "switch to documents, spreadsheets or presentations."
                ),
            )
        current = self.pending or self.group
        # A research visit made for the file returns to the group it came from:
        # from research the agent went on to the files group, wrote the file
        # there with write_file and never published it (staging corpus
        # 2026-11-11, a CSV with no link and a Markdown file for a PDF request).
        origin = (
            current
            if "publish_document" in self.own_tools(current)
            else self.research_origin
            if current == "research"
            else None
        )
        if (
            self.deliverable_pending is not None
            and self.deliverable_pending()
            and origin is not None
            and not self.builds_files(selected.group)
        ):
            # A factual document needs its facts first: the research group is
            # open whenever it is asked for, and each visit returns to the group
            # that publishes. Limited to one visit, a turn that wanted to search
            # was told to write from its own knowledge, and delivered a workbook
            # whose sources nobody had read. Any other group waits for the file.
            if (
                selected.group == "research"
                and origin == current
                and self.research_enabled
            ):
                self.research_origin = current
                self.pending, self.pending_focus = selected.group, selected.focus
                return dict(
                    group=self.pending,
                    tools=self.offered_tools(self.pending, self.pending_focus),
                    next_step=f"Research now, then switch back to the {current} group and call publish_document.",
                )
            if current == "research":
                raise ToolSelectionError(
                    "a file was requested and not produced yet",
                    error="deliverable_group_required",
                    group=origin,
                    next_step=f"Switch back to the {origin} group now and call publish_document with the researched content. Do not write the file with another tool.",
                )
            raise ToolSelectionError(
                "a file was requested and not produced yet",
                error="deliverable_group_required",
                group=current,
                # Without an attached source the agent gave up here (staging
                # 2026-11-10): say what to do in that case too.
                next_step=f"Stay in the {current} group. If a source is attached, read it there. "
                + (
                    "If a fact has to be found or checked, switch to the research group, then come back. "
                    if self.research_enabled
                    else "No web search is available in this turn: write what you know, and say in the file and in your answer what was not checked. "
                )
                + "Then call publish_document. Do not switch to another group before the file exists.",
            )
        self.pending, self.pending_focus = selected.group, selected.focus
        return dict(
            group=self.pending,
            tools=self.offered_tools(self.pending, self.pending_focus),
        )

    def offered_tools(self, group: str, focus: str | None) -> list[str]:
        """The tools a switch announces: those the next step declares."""
        if not delivery_tools_declared():
            return list((*CORE, *self.groups[group]))
        return list(self.selected(group, focus))
