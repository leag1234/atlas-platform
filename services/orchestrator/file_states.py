"""What became of each project file a turn changed: one state, one line.

The end of a turn said it from three places: the examiner's status block (from
the approval's record), the save (declined or expired) and the kept work. A
file whose proposal expired was then "awaiting approval", "not saved" and
"changes kept" in the same answer. Here each file of the turn has one state,
read once from what the save recorded, and one line that says what stands in
the project and what the person can do.

A file that was saved is a delivery: its card or its links say so
(file_results.append_deliverable_links). The lines below name it only when the
store made no deliverable of it. The name in a line is a link to the current
version of the file; its fragment names the state, for the project page, which
replaces the line once a later turn saved or proposed the file again, or the
person answered a change that waited (project_mode.js). A fragment never reaches a server.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from services.orchestrator import kept_work

DECLINED = "declined"
EXPIRED = "expired"
UNASKED = "unasked"
UNREADABLE = "unreadable"
WAITING = "waiting"
CHANGED = "changed"
BROKE = "broke"
FAILED = "failed"
# The reasons the save, the publication and the kept work record.
STATES = {
    kept_work.DECLINED: DECLINED,
    "expired": EXPIRED,
    kept_work.TURN_TIME: UNASKED,
    kept_work.TURN_FAILED: UNASKED,
    kept_work.UNREADABLE: UNREADABLE,
    kept_work.WAITING: WAITING,
    "changed_since": CHANGED,
    kept_work.BROKE: BROKE,
}


@dataclass(frozen=True)
class FileState:
    """How a project file the turn did not save stands."""

    name: str
    state: str
    kept: bool = False
    file_id: str = ""


def _place(path: str) -> str:
    """The project path of a workspace path (a base file is under its folder's
    identifier)."""
    folder, _, rest = path.partition("/")
    try:
        UUID(folder)
    except ValueError:
        return path
    return rest or path


def of(report: Mapping[str, Any], tools: Any) -> list[FileState]:
    """The files the turn changed and did not save, each once, with what an
    earlier turn left and still stands."""
    from services.orchestrator import examiner_turn

    saved = {
        str(entry["path"])
        for key in ("saved", "saved_modified", "unchanged")
        for entry in report.get(key) or []
    }
    reasons: dict[str, tuple[str, str]] = {}
    noted: set[str] = set()
    for change in report.get("changes") or []:
        noted.add(str(change.get("workspace_path") or ""))
        if change["state"] == "applied":
            saved.add(str(change["path"]))
        else:
            reasons[str(change["path"])] = (
                str(change["reason"]),
                str(change.get("file_id") or ""),
            )
    # New versions the examiner held until the end of the turn.
    collector = (
        examiner_turn.current.get()
        if examiner_turn.governing.get() is not None
        else None
    )
    for name, change in (collector.changes if collector is not None else {}).items():
        if change.state != "applied":
            reasons.setdefault(name, (change.reason, ""))
    answers = getattr(tools, "not_published_why", None)
    for name in getattr(tools, "not_published", None) or []:
        why = answers.get(name) if isinstance(answers, dict) else None
        reasons.setdefault(str(name), (str(why or kept_work.DECLINED), ""))
    for entry in report.get("not_saved") or []:
        if isinstance(entry, dict) and str(entry.get("path") or "") not in noted:
            name = _place(str(entry.get("path") or ""))
            reasons.setdefault(name, (str(entry.get("reason") or ""), ""))
    kept = {
        item.name: item
        for item in report.get("kept") or []
        if isinstance(item, kept_work.Kept)
    }
    for name, item in kept.items():
        # Left by an earlier turn: a change the person declined, or that was not
        # applied for what it broke, was said then, and one that waits has its
        # card there.
        if name not in reasons and item.reason not in (
            kept_work.DECLINED,
            kept_work.WAITING,
            kept_work.BROKE,
        ):
            aside = item.aside if item.aside in STATES else ""
            reasons[name] = (aside or item.reason, item.file_id)
    found = []
    for name, (reason, file_id) in reasons.items():
        if not name or name in saved:
            continue
        held = kept.get(name)
        found.append(
            FileState(
                name,
                STATES.get(reason.split(":", 1)[0].strip(), FAILED),
                held is not None,
                file_id or (held.file_id if held is not None else ""),
            )
        )
    return found


def link(name: str, org: str, project: str, file_id: str, state: str) -> str:
    """The name of a file as a link to its current version."""
    label = name.replace("[", "(").replace("]", ")")
    if not file_id:
        return f"`{name}`"
    route = f"/api/atlas/orgs/{org}/projects/{project}/files/{file_id}/content"
    return f"[{label}]({route}#atlas-file={state})"


def lines(
    report: Mapping[str, Any], tools: Any, org: str, project: str, lang: str
) -> str:
    """The files the turn changed that have no card of their own, then those it
    did not save, in the person's language; "" when there is none."""
    from services.orchestrator.work_progress import PLAN_LABELS
    from services.orchestrator.work_save import project_file_lines

    text = project_file_lines(
        dict(report, given=getattr(tools, "given_files", None) or []),
        org,
        project,
        lang,
    )
    words = PLAN_LABELS.get(lang, PLAN_LABELS["en"])
    # Behind the chat nobody was asked: only work that is kept is said.
    unattended = getattr(tools, "approvals_unattended", False) is True
    for item in of(report, tools):
        if unattended and not item.kept:
            continue
        said = words["unsaved_" + item.state].format(
            file=link(item.name, org, project, item.file_id, item.state)
        )
        if item.state not in (DECLINED, WAITING):
            # What to ask for: of this state when it has its own words.
            then = "unsaved_kept" if item.kept else "unsaved_lost"
            said += " " + words.get(f"{then}_{item.state}", words[then])
        text += "\n\n" + said
    return text
