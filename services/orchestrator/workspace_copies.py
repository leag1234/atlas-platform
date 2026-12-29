"""Which content of a project file is the current one, when the workspace of a
Work session holds a copy of it.

A session keeps its workspace from one turn to the next, so a file may exist
twice: in the project and in the workspace. "The two differ" was read as "this
turn changed the file": a copy an earlier turn left was written back over a
version published since, by this turn, by another conversation or by the
person, and the change was lost. Three rules replace it:

- a turn writes a workspace file over a project file only when it changed that
  workspace file: its bytes differ from those the turn started with (the
  digests the restored workspace gives, WorkExecution.snapshot). When the start
  is not known, bytes the project already held as an earlier version of the
  file are never written back (earlier_version);
- a publication brings the workspace copies of the file to the bytes published
  (follow). Bytes found there afterwards that no publication placed are a later
  change of the turn: the last content written wins, and a version still held
  for its approval is replaced by it before the person is asked (latest);
- when a turn starts, a copy that holds an earlier version of its file is
  brought to the current one (refresh). A copy whose bytes the project never
  held is work not saved yet: it is left as it is.

Nothing here raises: a copy that cannot be read or written never fails a
publication or a turn.
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import hashlib
import json
import logging
from pathlib import PurePosixPath
import time
from typing import Any

log = logging.getLogger(__name__)

# One call of the worker on the copies of a file, at most.
COPY_SECONDS = 15.0
# Kept for what follows the call: a publication is never lost to it.
RESERVE_SECONDS = 2.0
# The refresh of a whole workspace when a turn starts, at most.
REFRESH_SECONDS = 20.0


def digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


@dataclass
class Copies:
    """What the publications of this turn did to the workspace copies."""

    # Workspace path -> digest of the bytes a publication placed there last.
    placed: dict[str, str] = field(default_factory=dict)
    # Copies a publication could not bring to its bytes: whether they were
    # written before or after it is not known, the publication stands.
    unfollowed: set[str] = field(default_factory=set)
    # Project paths of the versions held for their approval.
    held: set[str] = field(default_factory=set)


def of(tools: Any) -> Copies:
    found = getattr(tools, "workspace_copies", None)
    if not isinstance(found, Copies):
        found = Copies()
        tools.workspace_copies = found
    return found


def start_state(workspace: Any) -> dict[str, str] | None:
    """The digest of each workspace file when the turn began, None: unknown."""
    found = workspace.metadata().get("start")
    return dict(found) if isinstance(found, dict) else None


def untouched(start: dict[str, str] | None, path: str, content: bytes | None) -> bool:
    """Whether the turn is known to leave this file as it found it."""
    return (
        start is not None and content is not None and start.get(path) == digest(content)
    )


def placed(tools: Any, path: str, content: bytes | None) -> bool:
    """Whether a publication of this turn left these bytes at this path."""
    return content is not None and of(tools).placed.get(path) == digest(content)


def unfollowed(tools: Any, path: str) -> bool:
    return path in of(tools).unfollowed


async def held_digests(execution: Any, file_id: str) -> set[str] | None:
    """The digests of every version of a project file, None when unread."""
    from services.retrieval.project_identity import ProjectError

    try:
        status, listing = await execution.broker.public(
            "GET", "files/" + file_id + "/versions"
        )
    except ProjectError:
        return None
    if status != 200:
        return None
    return {
        str(version["sha256"])
        for version in listing.get("items", [])
        if isinstance(version, dict) and version.get("sha256")
    }


def paths_of(tools: Any, folder_id: str, saved: str, path: PurePosixPath) -> list[str]:
    """Where the workspace may hold a copy of a published file: under its
    folder (a base file) or at the root (a file a turn wrote). Behind the
    chat a file may be saved under another name than the one the turn uses
    (work_save.chat_target): the turn's own name stands for it there."""
    from services.orchestrator import use_evidence

    names = [saved, folder_id + "/" + saved]
    if getattr(tools, "numbered_copies", False) is True:
        names += [str(path), path.name]
    return list(dict.fromkeys(filter(None, map(use_evidence.relative, names))))


async def _call(
    tools: Any, action: str, arguments: dict[str, Any], deadline: float
) -> dict[str, Any] | None:
    """One worker call within the time left, or None when it failed."""
    seconds = min(COPY_SECONDS, deadline - time.monotonic() - RESERVE_SECONDS)
    try:
        if seconds < 1:
            raise TimeoutError
        async with asyncio.timeout(seconds):
            result = await tools.workspace.invoke(action, arguments, seconds)
        if not isinstance(result, dict) or result.get("error"):
            raise ValueError
    except Exception as error:  # noqa: BLE001 - said in the log, never raised
        log.warning(
            json.dumps(
                {
                    "event": "workspace_copies_failed",
                    "action": action,
                    "error": type(error).__name__,
                }
            )
        )
        return None
    return result


async def follow(
    tools: Any,
    folder_id: str,
    saved: str,
    path: PurePosixPath,
    content: bytes,
    deadline: float,
    *,
    held: bool = False,
) -> None:
    """Bring the workspace copies of a published file to the published bytes;
    a file with no copy gets none. held: the version waits for its approval."""
    if getattr(tools, "workspace", None) is None:
        return
    copies = of(tools)
    if held:
        copies.held.add(saved)
    paths = paths_of(tools, folder_id, saved, path)
    result = await _call(
        tools,
        "update_copies",
        {"paths": paths, "content": base64.b64encode(content).decode()},
        deadline,
    )
    if result is None:
        copies.unfollowed.update(paths)
        return
    copies.unfollowed.difference_update(paths)
    updated = result.get("updated")
    for name in updated if isinstance(updated, list) else []:
        copies.placed[str(name)] = digest(content)


async def latest(
    tools: Any,
    folder_id: str,
    target: str | None,
    path: PurePosixPath,
    document: Any,
    deadline: float,
) -> tuple[Any, bool]:
    """The version to ask the approval of: the held one, or the workspace copy
    when the turn changed it after that version was held; and whether the
    copies are known to hold it already (nothing is left to follow)."""
    from services.orchestrator.terminal_client import VerifiedDocument
    from services.orchestrator.work_save import office_preview, skip_reason

    copies = of(tools)
    if target is None or target not in copies.held:
        return document, False
    copies.held.discard(target)
    paths = [
        name
        for name in paths_of(tools, folder_id, target, path)
        if name not in copies.unfollowed
    ]
    if not paths:
        return document, False
    result = await _call(tools, "read_copies", {"paths": paths}, deadline)
    found = result.get("copies") if result is not None else None
    if not isinstance(found, dict):
        return document, False
    start = start_state(tools.workspace)
    changed: list[tuple[float, str, bytes]] = []
    held: set[bytes] = set()
    for name, copy in found.items():
        content = base64.b64decode(copy["content"])
        held.add(content)
        if placed(tools, name, content) or untouched(start, name, content):
            continue
        # Without the start, only a copy a publication placed is known to
        # have been written since.
        if start is None and name not in copies.placed:
            continue
        if skip_reason(target, content) is None:
            changed.append((float(copy["modified"]), name, content))
    if changed:
        _, name, content = max(changed)
        copies.placed[name] = digest(content)
        log.warning(json.dumps({"event": "workspace_copy_newer_than_held_version"}))
        document = VerifiedDocument(
            content=content,
            preview=office_preview(target, content) or content,
            sha256=digest(content),
        )
    return document, held <= {document.content}


async def refresh(execution: Any, workspace: Any, tools: Any) -> None:
    """Bring the copies earlier turns left to the current version of their
    project file, unless they hold work that was never saved."""
    from services.orchestrator import work_save

    if not work_save.enabled() or not workspace.metadata().get("carried"):
        return
    try:
        async with asyncio.timeout(REFRESH_SECONDS):
            await _refresh(execution, workspace, tools)
    except Exception as error:  # noqa: BLE001 - the turn works with what it has
        log.warning(
            json.dumps(
                {"event": "workspace_refresh_failed", "error": type(error).__name__}
            )
        )


async def _refresh(execution: Any, workspace: Any, tools: Any) -> None:
    from services.orchestrator import use_evidence, work_save

    start = start_state(workspace)
    if not start:
        return
    began = time.monotonic()
    status, folders = await execution.broker.public("GET", "folders")
    if status != 200:
        return
    items = list(folders.get("items", []))
    folder_ids = {str(folder["id"]) for folder in items}
    default = await work_save.deliverables_folder(execution) or work_save.root_folder(
        items
    )
    existing = await work_save.project_file_paths(execution)
    refreshed = unsaved = 0
    for path, found in start.items():
        at = work_save.place(path, folder_ids, default)
        if at is None or use_evidence.harness_file(path):
            continue
        folder_id, relative = at
        if getattr(tools, "numbered_copies", False) is True:
            name = work_save.chat_target(
                relative,
                None,
                folder_id,
                existing,
                getattr(tools, "earlier_answers", []),
                execution.broker.project,
            )
            if name is None:
                continue
            relative = name
        entry = existing.get(folder_id + "/" + relative)
        if entry is None or entry.get("sha256") in (None, found):
            continue
        versions = await held_digests(execution, str(entry["file_id"]))
        if versions is None or found not in versions:
            unsaved += 1
            continue
        content = await execution.broker.content(
            str(entry["file_id"]),
            str(entry["version_id"]),
            execution.session["effective_limits"]["expanded_bytes"],
        )
        result = await workspace.invoke(
            "update_copies",
            {"paths": [path], "content": base64.b64encode(content).decode()},
            COPY_SECONDS,
        )
        if result.get("updated") != [path]:
            continue
        start[path] = digest(content)
        workspace.save(dict(workspace.metadata(), start=start))
        refreshed += 1
    log.warning(
        json.dumps(
            {
                "event": "workspace_refreshed",
                "files": len(start),
                "refreshed": refreshed,
                "unsaved": unsaved,
                "seconds": round(time.monotonic() - began, 3),
            }
        )
    )
