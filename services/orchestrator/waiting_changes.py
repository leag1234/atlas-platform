"""The changes of project files a turn proposes: the turn does not wait for the
person.

In project mode the overwrite of a file is the person's decision. A turn asked
for it and waited, up to two minutes a file: a person who was away found an
expired card and work to ask for again. The change is now given to the store,
exact bytes included (services/retrieval/project_proposals.py), where it waits
up to seven days; the person's click writes it, whether the turn, its session
or the service that ran it still exist.

- propose: one changed file is given to the store. The turn goes on at once,
  and the card is on the page.
- look: once per turn, when everything is proposed, the turn leaves LOOK_SECONDS
  to a person who is watching. What they accept or decline meanwhile is part of
  this turn: its links, its status and its examination say it as it is. The page
  reads the events every 1.5 s, so the card is there about two seconds after the
  change is proposed, and five or six are left to press a button that names one
  file. Longer would hold the answer of everyone who is not there; the click has
  the same effect after it.

The turn's record of each file is changed in place (work_save.note_change,
not_published, the examiner's collector): what reads them needs no third
state of its own.

Behind the chat, and for the versions Atlas makes of a file the same turn
created, nobody is asked: work_save.approved_overwrite, unchanged.
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import time
from typing import Any

WAITING = "waiting"
LOOK_SECONDS = 8.0
POLL_SECONDS = 0.5
# What proposing one file may need of the time a turn has left.
PROPOSE_SECONDS = 10.0


@dataclass
class Waiting:
    """One change of this turn the store keeps for the person."""

    path: str
    approval: dict[str, Any]
    content: bytes = field(repr=False)
    preview: bytes = field(default=b"", repr=False)


def of(tools: Any) -> dict[str, Waiting]:
    """The changes this turn proposed and nobody answered yet, by their path."""
    found = getattr(tools, "waiting_changes", None)
    if not isinstance(found, dict):
        found = {}
        tools.waiting_changes = found
    return found


async def _said(tools: Any, approval: dict[str, Any], decision: str) -> None:
    await tools.emit(
        "approval",
        tool="request_approval",
        label="Approval " + decision,
        status="running" if decision == "required" else "completed",
        output=dict(
            approval=approval
            if decision == "required"
            else dict(approval, decision=decision)
        ),
    )


async def propose(
    tools: Any,
    effect: dict[str, Any],
    content: bytes,
    *,
    strategy: str = "edited_in_place",
    sources: list[str] | None = None,
    preview: bytes = b"",
) -> tuple[Waiting | None, str]:
    """Give the store the bytes a turn wants to write over a project file: the
    change that waits, or None and why it could not be kept."""
    from services.orchestrator import examiner_turn
    from services.retrieval.project_identity import ProjectError

    execution = tools.execution
    path = str(effect["path"])
    # What the examination of these bytes found wrong is said on the card: the
    # person would else replace a version that worked without knowing it.
    governed = examiner_turn.governing.get()
    failing = governed.open_checks(effect["sha256"]) if governed is not None else []
    before = of(tools).get(path)
    if before is not None:
        # The person may have declined the turn's first version already: the
        # same turn does not ask them for another one.
        known = await states(execution) or {}
        found = known.get(str(before.approval["id"]))
        if found is not None and found["state"] == "denied":
            return None, "denied"
    try:
        kept = await execution.broker.call(
            "propose",
            dict(
                execution.fence(),
                effects=effect,
                strategy=strategy,
                source_version_ids=list(dict.fromkeys(sources or [])),
                content=base64.b64encode(content).decode(),
                **({"open_checks": failing} if failing else {}),
            ),
        )
    except ProjectError as error:
        detail = str(error.args[-1] if error.args else error)
        return None, "approval_failed: " + detail[:80]
    waiting = Waiting(path, dict(kept["approval"]), content, preview)
    of(tools)[path] = waiting
    await _said(tools, waiting.approval, "required")
    return waiting, ""


async def withdraw(tools: Any, name: str, file_id: str, content: bytes) -> None:
    """The turn put a file back as the project holds it: the change of it that
    waited is no longer proposed."""
    from services.orchestrator.work_save import overwrite_effects

    execution = tools.execution
    status, file = await execution.broker.public("GET", "files/" + file_id)
    if status == 200 and str(file["relative_path"]) == name:
        await execution.broker.call(
            "propose",
            dict(
                execution.fence(),
                effects=overwrite_effects(file, content),
                strategy="edited_in_place",
                source_version_ids=[],
                content=base64.b64encode(content).decode(),
            ),
        )


async def states(execution: Any) -> dict[str, dict[str, Any]] | None:
    """The member's proposals by identifier, None when they cannot be read."""
    from services.retrieval.project_identity import ProjectError

    try:
        status, listed = await execution.broker.public("GET", "approvals")
    except ProjectError:
        return None
    if status != 200:
        return None
    return {str(item["id"]): item for item in listed["items"]}


async def look(tools: Any, report: dict[str, Any], seconds: float) -> None:
    """Leave a person who is watching the time to answer, once for all the
    changes of the turn, and record what they decided."""
    waiting = of(tools)
    if not waiting:
        return
    execution = tools.execution
    deadline = time.monotonic() + max(0.0, min(LOOK_SECONDS, seconds))
    while waiting:
        await execution.check()
        known = await states(execution)
        for path, change in list(waiting.items()):
            found = (known or {}).get(str(change.approval["id"]))
            if found is None or found["state"] == WAITING:
                continue
            await _answered(tools, report, change, str(found["state"]))
            waiting.pop(path)
            await _said(tools, dict(found["approval"]), str(found["state"]))
        left = deadline - time.monotonic()
        if left <= 0:
            break
        await asyncio.sleep(min(POLL_SECONDS, left))
    for change in waiting.values():
        await _said(tools, change.approval, WAITING)


async def _answered(
    tools: Any, report: dict[str, Any], change: Waiting, state: str
) -> None:
    """The person's answer replaces "waiting" wherever the turn recorded it."""
    from services.orchestrator import examiner_turn

    applied = state == "allowed"
    reason = "" if applied else state
    for noted in report.get("changes") or []:
        if noted["approval_id"] == change.approval["id"]:
            noted.update(state="applied" if applied else "not_applied", reason=reason)
            for entry in list(report.get("not_saved") or []):
                if entry["path"] == noted["workspace_path"]:
                    entry["reason"] = reason
                    if applied:
                        report["not_saved"].remove(entry)
    if not applied:
        examiner_turn.changed(
            change.path,
            change.content,
            "not_applied",
            reason,
            str(change.approval["id"]),
            change.preview,
        )
        if change.path in getattr(tools, "not_published", ()):
            tools.not_published_why[change.path] = reason
        return
    if change.path in getattr(tools, "not_published", ()):
        tools.not_published.remove(change.path)
        tools.not_published_why.pop(change.path, None)
    examiner_turn.changed(
        change.path,
        change.content,
        "applied",
        "",
        str(change.approval["id"]),
        change.preview,
    )
    public = tools.execution.broker.public
    status, found = await public("GET", "approvals/" + str(change.approval["id"]))
    delivered = found.get("deliverable") if status == 200 else None
    if isinstance(delivered, dict):
        report.setdefault("receipts", []).append(delivered)
        version = str(delivered["file_version_id"])
    else:
        # Saved without a deliverable of its own: its link is the file's.
        file_id = str(change.approval["version_refs"][0]["file_id"])
        status, file = await public("GET", "files/" + file_id)
        version = str(file.get("version_id") or "") if status == 200 else ""
    report.setdefault("saved_modified", []).append(
        {
            "path": change.path,
            "file_id": str(change.approval["version_refs"][0]["file_id"]),
            "file_version_id": version,
            "delivered": isinstance(delivered, dict),
        }
    )
