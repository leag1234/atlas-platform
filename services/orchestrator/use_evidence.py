"""Uses of a deliverable observed in tool results, never in the narration.

A file the person will operate (recompute a workbook after changing an input,
open an app and use it, page through a deck) was delivered after checks that
only read it: nobody had used it, and what failed in use reached the person
(owner direction 2026-12-25, acceptance by use). Before a Work deliverable is
published, the agent uses it the way the person will; the model chooses how,
from the request. The harness gives three things:

- the file in the workspace: a file the office engine built or a publication
  rendered is written there too (materialize), at the path it is published
  under, before its checks;
- the record of each execution that used it (observe): use_file and use_app,
  whose arguments name the file, and run_command whose command or output
  names it. A use is keyed by the file's path and the sha256 of its content
  at that moment, so editing or rebuilding the file leaves the earlier uses
  on its earlier content, as code_verification.Verification does with tests;
- a gate in publish(): a file with no use of its current content is refused
  once (use_not_shown), when the turn has time for the use; the uses found
  go to the checks of the file (current), which judge what was executed.

ATLAS_USE_GATE=0 turns all of it off (the behaviour before it); the
instruments themselves stay offered (work_tool_selection.py, ATLAS_USE_TOOLS).
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

log = logging.getLogger(__name__)

# The instruments made to use a file (use_tools.py); their arguments name it
# as "path", and their result gives the sha256 of the bytes they used.
USE_TOOLS = ("use_file", "use_app")
# The workspace area the harness owns: what the instruments write there (pages
# drawn by use_file, code_worker.use_render) is never a project file.
HARNESS_AREA = "out/use/"
# Tools that write a file's text: its earlier content is gone.
WRITING_TOOLS = frozenset({"write_file", "edit_file"})
WORKSPACE = "/workspace/"
# Characters around a path in a command or its output (quotes, brackets,
# shell operators, separators of arguments and labels).
SEPARATORS = "'\"`()[]{},;:=<>|&"
# Files whose content is read after one call, at most (each read is a call
# of the worker).
READ_PER_CALL = 3
READ_SECONDS = 30.0
# What the checks of a file receive: its latest uses, each bounded.
KEPT_USES = 4
ACTION_CHARACTERS = 200
OUTCOME_CHARACTERS = 400
# A file Atlas writes into the workspace: the publication's own limit.
MATERIALIZE_BYTES = 16 * 1024 * 1024
MATERIALIZE_SECONDS = 60.0

USE_NOT_SHOWN = (
    "use_not_shown: Before publishing, use the file at {path} in the workspace "
    "the way the person will use it (for example change an input and "
    "recompute, open and operate it, render and count its pages), with "
    "use_file, use_app or run_command. A use counts for the exact content it "
    "used: if you change or rebuild the file afterwards, use it again before "
    "publishing. Then publish it."
)
# Said when the file was used, but not in its current content.
CHANGED = " This file changed since you last used it."
# A file built in the workspace is published from there byte for byte; one
# written from content is the same file when the same content is sent again.
EXACT = (
    " To publish exactly the file you used, call publish_document with path "
    "{path}, its sources and no content."
)
PLACED = (
    "The built file is at {path} in the workspace: use it there as the person "
    "will (use_file, use_app or run_command) before publishing it again."
)


def enabled() -> bool:
    return os.environ.get("ATLAS_USE_GATE", "1") != "0"


@dataclass(frozen=True)
class Use:
    tool: str
    action: str
    outcome: str
    sha256: str

    def summary(self) -> str:
        return f"{self.tool} {self.action} -> {self.outcome}"


@dataclass
class UseEvidence:
    # The content last seen of each workspace file (sha256), None once a
    # call may have changed it without being read again.
    known: dict[str, str | None] = field(default_factory=dict)
    uses: dict[str, list[Use]] = field(default_factory=dict)
    # Files refused once in this turn for want of a use.
    refused: set[str] = field(default_factory=set)
    # The copies Atlas wrote into the workspace (path -> sha256): delivered by
    # their publication, never saved again by work_save.
    placed: dict[str, str] = field(default_factory=dict)
    # The copy the current publication call wrote, named in its result.
    last_placed: str | None = None
    # Workspace files a publication delivered (path -> sha256 of the bytes
    # built): the agent's own file, delivered, is not saved again either.
    delivered: dict[str, set[str]] = field(default_factory=dict)
    # A published file derived from the bytes built (a recalculated
    # workbook, spreadsheet_values.py): its sha256 -> that of the bytes built.
    derived: dict[str, str] = field(default_factory=dict)

    def add(self, path: str, use: Use) -> None:
        kept = self.uses.setdefault(path, [])
        kept.append(use)
        del kept[: -2 * KEPT_USES]

    def of_content(self, path: str, digest: str) -> list[Use]:
        return [use for use in self.uses.get(path, ()) if use.sha256 == digest]

    def summaries(self, path: str, digest: str) -> list[str]:
        return [use.summary() for use in self.of_content(path, digest)][-KEPT_USES:]

    async def record(
        self,
        tools: Any,
        path: str,
        tool: str,
        action: str,
        outcome: str,
        *,
        instrument: bool,
        unchanged: bool,
        reported: Any = None,
    ) -> None:
        """One execution that named the file: a use when it left the file as
        it was. A command that created or rewrote it built it (the new content
        is remembered, unused); an instrument may meet a file first. An
        instrument that reports the sha256 of the bytes it used is a use of
        exactly those bytes, whatever was seen before."""
        before = self.known.get(path)
        if isinstance(reported, str) and len(reported) == 64:
            self.known[path] = reported
            self.add(
                path,
                Use(
                    tool,
                    action[:ACTION_CHARACTERS],
                    outcome[:OUTCOME_CHARACTERS],
                    reported,
                ),
            )
            log.info(json.dumps({"event": "use_observed", "tool": tool}))
            return
        if unchanged and before:
            after: str | None = before
        else:
            after = await digest(tools, path)
        if after is None:
            return
        self.known[path] = after
        if after == before or (instrument and before is None):
            self.add(
                path,
                Use(
                    tool,
                    action[:ACTION_CHARACTERS],
                    outcome[:OUTCOME_CHARACTERS],
                    after,
                ),
            )
            log.info(json.dumps({"event": "use_observed", "tool": tool}))


def of(tools: Any, *, create: bool = False) -> UseEvidence | None:
    """The turn's evidence, when the gate is on; created by the Work tools."""
    if not enabled():
        return None
    found = getattr(tools, "use_evidence", None)
    if isinstance(found, UseEvidence):
        return found
    if not create:
        return None
    found = UseEvidence()
    tools.use_evidence = found
    return found


def relative(path: str) -> str:
    """The workspace path of a name, or "" for a name outside the workspace."""
    text = path.strip()
    if text.startswith(WORKSPACE):
        text = text[len(WORKSPACE) :]
    if not text or text.startswith("/") or "\\" in text or "\x00" in text:
        return ""
    parts = [part for part in text.split("/") if part not in {"", "."}]
    if not parts or ".." in parts:
        return ""
    return "/".join(parts)


def deliverable_suffixes() -> set[str]:
    from packages.doc_render.renderer import RENDERED_SUFFIXES
    from packages.text_deliverables import TEXT_MIMES

    return {*RENDERED_SUFFIXES, *TEXT_MIMES}


def named_paths(text: str) -> list[str]:
    """Workspace paths of deliverable files a command or an output names."""
    suffixes = deliverable_suffixes()
    spaced = "".join(
        " " if character in SEPARATORS else character for character in text
    )
    found: list[str] = []
    for token in spaced.split():
        # A sentence of the output may end on the name.
        path = relative(token.rstrip("."))
        if (
            path
            and PurePosixPath(path).suffix.lower() in suffixes
            and path not in found
        ):
            found.append(path)
    return found


def bounded(value: Any, depth: int = 0) -> Any:
    """A tool result small enough to quote: long strings (pictures as base64)
    are replaced by their size, collections are cut."""
    if isinstance(value, str):
        if len(value) > 1000:
            return f"<{len(value)} characters>"
        return value if len(value) <= 160 else value[:160] + "..."
    if depth >= 3 and isinstance(value, (dict, list, tuple)):
        return "..."
    if isinstance(value, dict):
        return {
            str(key): bounded(item, depth + 1) for key, item in list(value.items())[:12]
        }
    if isinstance(value, (list, tuple)):
        return [bounded(item, depth + 1) for item in list(value)[:8]]
    return value


def excerpt(output: str) -> str:
    """The start and the end of an output (a result first, an error last)."""
    text = output.strip()
    if len(text) <= OUTCOME_CHARACTERS:
        return text
    head = OUTCOME_CHARACTERS * 5 // 8
    tail = OUTCOME_CHARACTERS - head - 5
    return text[:head] + " ... " + text[-tail:]


async def digest(tools: Any, path: str) -> str | None:
    """The sha256 of a workspace file as it is now, or None when unread."""
    workspace = getattr(tools, "workspace", None)
    if workspace is None:
        return None
    try:
        read = await workspace.invoke("read_file_bytes", {"path": path}, READ_SECONDS)
        if not isinstance(read, dict) or not isinstance(read.get("content"), str):
            return None
        raw = base64.b64decode(read["content"], validate=True)
    except Exception:  # noqa: BLE001 - an unread file is not evidence
        return None
    return hashlib.sha256(raw).hexdigest()


async def observe(tools: Any, name: str, arguments: Any, result: Any) -> None:
    """Record what one tool call did with the deliverables; never raises."""
    evidence = of(tools)
    if evidence is None or not isinstance(result, dict):
        return
    try:
        args = json.loads(arguments) if isinstance(arguments, str) else arguments
        if isinstance(args, dict):
            await _observe(tools, evidence, name, args, result)
    except Exception as error:  # noqa: BLE001 - the record never fails a tool
        log.warning(
            json.dumps({"event": "use_observe_failed", "error": type(error).__name__})
        )


async def _observe(
    tools: Any,
    evidence: UseEvidence,
    name: str,
    args: dict[str, Any],
    result: dict[str, Any],
) -> None:
    if name in WRITING_TOOLS:
        path = relative(str(args.get("path", "")))
        if path and not result.get("error"):
            evidence.known[path] = None
        return
    if name in USE_TOOLS:
        path = relative(str(args.get("path", "")))
        if not path or result.get("error"):
            return
        action = json.dumps(
            bounded({key: value for key, value in args.items() if key != "path"}),
            ensure_ascii=False,
        )
        await evidence.record(
            tools,
            path,
            name,
            action,
            json.dumps(bounded(result), ensure_ascii=False),
            instrument=True,
            unchanged=result.get("workspace_changed") is False,
            reported=result.get("sha256"),
        )
        return
    if name != "run_command":
        return
    command = str(args.get("command", ""))
    output = str(result.get("output", ""))
    named = list(dict.fromkeys([*named_paths(command), *named_paths(output)]))
    # Files already seen first: they are the deliverables of the turn.
    paths = sorted(named, key=lambda path: path not in evidence.known)[:READ_PER_CALL]
    if result.get("error") or result.get("timed_out") or result.get("exit_code") != 0:
        # Not a use; a file it named may have changed meanwhile.
        if result.get("workspace_changed") is not False:
            for path in paths:
                if path in evidence.known:
                    evidence.known[path] = None
        return
    for path in paths:
        await evidence.record(
            tools,
            path,
            "run_command",
            command,
            f"exit 0: {excerpt(output)}",
            instrument=False,
            unchanged=result.get("workspace_changed") is False,
        )


async def materialize(tools: Any, path: str, raw: bytes, seconds: float) -> str:
    """Write a built file into the workspace at its path; return that path,
    or "" when it could not be written (no workspace writer, too large, a
    failure: the file is then published as before, without the gate)."""
    evidence = of(tools)
    key = relative(path)
    workspace = getattr(tools, "workspace", None)
    write = getattr(workspace, "write_bytes", None)
    if (
        evidence is None
        or not key
        or not callable(write)
        or not 0 < len(raw) <= MATERIALIZE_BYTES
    ):
        return ""
    try:
        await write(key, raw, max(1.0, min(seconds, MATERIALIZE_SECONDS)))
    except Exception as error:  # noqa: BLE001 - published as before
        log.warning(
            json.dumps(
                {"event": "use_materialize_failed", "error": type(error).__name__}
            )
        )
        return ""
    content = hashlib.sha256(raw).hexdigest()
    evidence.known[key] = content
    evidence.placed[key] = content
    evidence.last_placed = key
    return key


def harness_file(path: str) -> bool:
    """Whether a workspace file lies in the area the harness owns."""
    return (relative(path) + "/").startswith(HARNESS_AREA)


def placed_copy(tools: Any, path: str, content: bytes) -> bool:
    """Whether a workspace file is the copy Atlas wrote for a publication,
    unchanged: its publication delivered it (or refused it), work_save does
    not save it again."""
    evidence = of(tools)
    if evidence is None:
        return False
    key = relative(path)
    found = hashlib.sha256(content).hexdigest()
    return evidence.placed.get(key) == found or found in evidence.delivered.get(key, ())


def derived(tools: Any, published: bytes, built: bytes) -> None:
    """Record that a publication carries other bytes than those built."""
    evidence = of(tools)
    if evidence is None or published == built:
        return
    evidence.derived[hashlib.sha256(published).hexdigest()] = hashlib.sha256(
        built
    ).hexdigest()


def delivered(tools: Any, path: str, built: bytes) -> None:
    """Record the workspace file a publication delivered."""
    evidence = of(tools)
    if evidence is None or not path:
        return
    evidence.delivered.setdefault(path, set()).add(hashlib.sha256(built).hexdigest())


def gate(
    tools: Any, path: str, content: bytes, *, may_refuse: bool, exact: bool
) -> None:
    """Refuse once a file in the workspace with no use of this content.

    may_refuse is False when the turn has no time left for the use (the
    publication's repair_fits) or already chose to deliver as it is. The uses
    found are kept for the checks of this publication (current); a file
    refused once, or with no time, passes and is logged (use_missing).
    """
    evidence = of(tools)
    if evidence is None or not path:
        return
    found = hashlib.sha256(content).hexdigest()
    # Uses of the bytes built count for a file derived from them.
    found = evidence.derived.get(found, found)
    evidence.known[path] = found
    seen = evidence.summaries(path, found)
    tools.file_uses = seen
    if seen:
        log.info(json.dumps({"event": "use_shown", "uses": len(seen)}))
        return
    if may_refuse and path not in evidence.refused:
        evidence.refused.add(path)
        log.info(
            json.dumps(
                {
                    "event": "use_not_shown",
                    "suffix": PurePosixPath(path).suffix.lower(),
                }
            )
        )
        raise ValueError(
            USE_NOT_SHOWN.format(path=path)
            + (CHANGED if evidence.uses.get(path) else "")
            + (EXACT.format(path=path) if exact else "")
        )
    log.warning(
        json.dumps(
            {
                "event": "use_missing",
                "suffix": PurePosixPath(path).suffix.lower(),
                "refused_before": path in evidence.refused,
            }
        )
    )


def current(tools: Any) -> list[str]:
    """The uses of the file being published, for its checks (bounded)."""
    found = getattr(tools, "file_uses", None)
    if not isinstance(found, list):
        return []
    return [str(item) for item in found][:KEPT_USES]


def located(tools: Any, error: ValueError) -> ValueError:
    """A refusal of a file Atlas wrote into the workspace names where it is."""
    evidence = of(tools)
    where = evidence.last_placed if evidence is not None else None
    text = str(error)
    if not where or type(error) is not ValueError or text.startswith("use_not_shown"):
        return error
    return ValueError(text + " " + PLACED.format(path=where))


def with_place(tools: Any, result: dict[str, Any]) -> dict[str, Any]:
    evidence = of(tools)
    if evidence is None or not evidence.last_placed:
        return result
    return dict(result, workspace_file=evidence.last_placed)
