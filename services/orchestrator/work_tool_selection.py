"""REQ-PROJ-05: deterministic, per-turn Work declarations within gateway capacity.

Three tools are always available: plan, exact approval, and group switching.
Each group adds at most five tools. Documents cover reading/comparing/converting
and publishing; spreadsheets/presentations include command-based inspection;
code covers repository scratch edits/tests; files covers discovery/organization.
Switching only changes discovery on the next model step; it grants no authority.
All execution still passes the scoped broker and worker checks.
"""

import re
from collections.abc import Callable
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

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
CORE = ("update_plan", "request_approval", "switch_tool_group")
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
            self.groups["connectors"] = connector_tools.NAMES
        from services.orchestrator.work_pictures import enabled as pictures_enabled

        if pictures_enabled():
            # A document that shows pictures draws them first (work_pictures.py).
            for name in ("documents", "presentations"):
                self.groups[name] = (*self.groups[name], "make_pictures")
        from services.orchestrator import office_build

        if office_build.enabled():
            # The office engine builds a file from a script (office_build.py),
            # offered right after publish_document so the shortened list keeps it.
            for name in ("documents", "spreadsheets", "presentations"):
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
        self.researched_before_file = False
        # The publishing group a research visit came from: the visit returns there.
        self.research_origin: str | None = None
        self.focus: str | None = None
        self.pending_focus: str | None = None
        self.verified = False
        self.reopen_enabled = False
        self.memory_enabled = False
        self.skills_enabled = False
        self.schedules_enabled = False
        self.scheduled_publication = False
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
        switch_schema = Switch.model_json_schema()
        switch_schema["properties"]["group"]["enum"] = [
            g for g in self.groups if g not in {"remote", "research"}
        ]
        from packages.tool_results import declaration

        self.catalog["reopen_result"] = declaration()
        from packages.project_memory_tool import declaration as memory_declaration

        self.catalog["project_memory"] = memory_declaration()
        self.catalog["switch_tool_group"] = dict(
            type="function",
            function=dict(
                name="switch_tool_group",
                description="Select tools for the next step. Valid groups: documents (read/compare/convert/publish), spreadsheets or presentations (read/convert/commands/publish), code (read/search/edit/write/run_command), files (list/read/search/write/organize). Keeps plan, approval and reopen_result tools. Supply optional focus with any tool from the selected group to bring it into the four available group slots. Does not grant permissions.",
                parameters=switch_schema,
            ),
        )
        if "connectors" in self.groups:
            switch = self.catalog["switch_tool_group"]["function"]
            if isinstance(switch, dict):
                switch["description"] = switch["description"].replace(
                    "files (list/read/search/write/organize)",
                    "files (list/read/search/write/organize), connectors (the user's own MCP servers, online or on their computer: add, list, change or forget one)",
                    1,
                )

        if self.remote_enabled:
            self.enable_remote()
        if self.research_enabled:
            self.enable_research()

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
        self.groups.update(selection.groups)
        self.catalog.update(selection.catalog)
        switch = self.catalog["switch_tool_group"]["function"]
        if not isinstance(switch, dict):
            raise ValueError("Invalid switch declaration")
        switch["parameters"]["properties"]["group"]["enum"] = self.offered_groups()
        switch["description"] += " Connector groups: " + str(selection.labels)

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

    @property
    def names(self) -> tuple[str, ...]:
        group = self.groups[self.group]
        # Memory consumes another declaration slot. Keep document read/publish
        # reachable there while preserving the catalog order for older sessions.
        if self.memory_enabled and self.group in {
            "documents",
            "spreadsheets",
            "presentations",
        }:
            primary = (
                "read_document",
                "publish_document",
                *(("build_office_file",) if "build_office_file" in group else ()),
                "read_file" if self.group == "documents" else "run_command",
            )
            group = (*primary, *(name for name in group if name not in primary))
        if self.focus in group:
            group = (self.focus, *(name for name in group if name != self.focus))
        if self.group == "code" and self.verified:
            group = (
                "forge_action",
                *(name for name in group if name != "forge_action"),
            )
        extra: tuple[str, ...] = ()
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
        # Code and remote keep their whole group: at most 4 extras (schedules and
        # scheduled publication never meet) keep both within 16 declarations.
        selected_group = (
            group if self.group in {"code", "remote"} else group[: 5 - len(extra)]
        )
        if self.deliverable_pending is not None and self.deliverable_pending():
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

    def allows(self, name: str) -> bool:
        """Whether a call may run: a declared tool, or any tool of the current
        group. The declarations of an office group are cut to five to keep the
        list short; a tool of that group left out of them (write_file, for a
        workbook built by a script) was refused as not selected, and a switch
        was refused while the file was pending (staging 365)."""
        return name in self.names or name in self.groups.get(self.group, ())

    def declarations(self) -> list[dict[str, object]]:
        # The model asks for declarations at the next dispatch. Already-issued
        # calls in the current batch retain the group they were offered.
        if self.pending is not None:
            self.group, self.pending = self.pending, None
            self.focus, self.pending_focus = self.pending_focus, None
        return [self.catalog[name] for name in self.names]

    def builds_files(self, group: str) -> bool:
        """Whether a group can produce the pending file: it publishes one, or it
        writes and runs a script whose office file is saved to the project
        (work_save.office_preview). The script route was refused while a file
        was pending, and the turn repeated the switch until it was stopped
        (production 368, a budget workbook)."""
        tools = self.groups.get(group, ())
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
            if "publish_document" in self.groups.get(current, ())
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
            # A factual document may need its facts first: one visit to the
            # research group is allowed before the file exists (a summary asked
            # in the chat failed here, staging 2026-11-10). Any other group, or a
            # second visit, still has to wait for the file.
            if (
                selected.group == "research"
                and origin == current
                and self.research_enabled
                and not self.researched_before_file
            ):
                self.researched_before_file = True
                self.research_origin = current
                self.pending, self.pending_focus = selected.group, selected.focus
                return dict(
                    group=self.pending,
                    tools=list((*CORE, *self.groups[self.pending])),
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
                next_step=f"Stay in the {current} group. If a source is attached, read it there; otherwise write the content from your own knowledge now. Then call publish_document. Do not switch groups before the file exists.",
            )
        self.pending, self.pending_focus = selected.group, selected.focus
        return dict(group=self.pending, tools=list((*CORE, *self.groups[self.pending])))
