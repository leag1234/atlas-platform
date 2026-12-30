"""The work a turn did and the project does not hold is kept, and the next
turn starts from it.

A Work turn that ended on one of its own limits saved nothing of the project
files it had changed, and "go on" opened another Work session: the interface
opens one whenever the last turn failed or a file has a new version, and the
workspace of the earlier session stayed with it. The work started again from
the original files and ended the same way (production 405).

What is kept: at the end of every turn (record), each change of a project file
that was not applied (it waits for the person's answer, who may have declined
it, the turn had no time left to ask, the file does not open as the turn left
it), and what a turn an exception ended had made. The bytes go to an area of the workspace the
harness owns, beside a manifest that says for each file the version it was
changed from and why it is not applied. The workspace is already kept from one
turn to the next (ATLAS_WORK_CARRY), with its own expiry.

What the next turn of the conversation does with it (begin), under the same
session or another one:

- a change that still applies is put in place, and counts as this turn's own
  change: the person is asked to approve it when the turn ends. One that waits
  for their answer already (waiting_changes.py; the store says so, and gives
  its bytes when no workspace holds them) is not proposed again as it is: only
  a further change of the file is, and takes its place;
- a change the person declined, or made from a version that is no longer the
  project's, is never put in place: the project's version stands and the kept
  one stays aside, where the writer can read it;
- either way the writer is told what is kept, where, and why (context), and
  the person reads in the answer what is still kept and not applied
  (file_states.py).

A turn that did no work (it only answered) asks for no approval: what was kept
stays kept. A turn the person stopped keeps nothing more than before.

Nothing here raises: work that cannot be kept or read is said in the log, and
the turn goes on.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
import json
import logging
from pathlib import PurePosixPath
from typing import Any

from services.orchestrator import use_evidence, workspace_copies

log = logging.getLogger(__name__)

AREA = use_evidence.HARNESS_AREA + "kept/"
MANIFEST = AREA + "manifest.json"
# One file, what the worker reads back at most; and all of them.
FILE_BYTES = 16 * 1024 * 1024
KEPT_BYTES = 48 * 1024 * 1024
KEPT_FILES = 50
CALL_SECONDS = 30.0
# The whole of a turn's start, or end.
BEGIN_SECONDS = 60.0
RECORD_SECONDS = 60.0

LEFT_OUT = frozenset({"content", "aside"})

DECLINED = "denied"
UNREADABLE = "unreadable"
TURN_TIME = "turn_time"
TURN_FAILED = "turn_failed"
WAITING = "waiting"
EXPIRED = "expired"
# Behind the chat nobody is asked: a version that no longer meets what the
# current one was proven to meet does not take its place (work_save.py).
BROKE = "broke_what_was_verified"
# Not worth keeping: the project never stores such a file.
NEVER = frozenset({"type"})

ABOUT = (
    "Work an earlier turn of this conversation did and the project does not "
    "hold yet. Resume from it when the person's message goes on with that work; "
    "do not start it again from the project's version."
)
IN_PLACE = (
    "The file at this path already holds the change. The person is asked to "
    "approve it when this turn ends."
)
ALREADY_WAITING = (
    "The file at this path already holds the change, which waits for the person's "
    "approval on its card. Do not propose it again; if they ask for more, change "
    "the file at this path: the new version takes the place of the one that waits. "
    "Until they accept it, the project file is unchanged."
)
UNFINISHED = (
    "The file at this path holds the change, which was stopped in the middle: it "
    "does not open as it is. End or undo the change."
)
ASIDE = {
    DECLINED: "The person declined this change: the project's version stands. This "
    "copy is only for reference; do not apply it again unless they ask for it.",
    BROKE: "This version no longer met what had been verified of the project's "
    "version, which stands. To go on with that change, start from this copy and "
    "correct it. If the person asks for this version as it is, write this copy over "
    "the project file, unchanged.",
    "changed_since": "The project file changed after this copy was made, and its "
    "current version stands. Apply to it what is still needed from this copy.",
    "replaced": "A later change of this file waits for the person's approval in its "
    "place. This copy is only for reference.",
    "file_removed": "The project file no longer exists. This copy is only for "
    "reference.",
}


@dataclass
class Kept:
    """One file of an earlier turn the project does not hold as it was left."""

    name: str
    path: str
    digest: str
    # The version it was changed from; "" for a new file.
    base: str
    reason: str
    file_id: str = ""
    content: bytes = field(default=b"", repr=False)
    # What this turn did with it: "" in place, else why it stays aside (ASIDE).
    aside: str = ""

    @property
    def store(self) -> str:
        """Where the area holds its bytes, under a name that keeps its type."""
        return AREA + self.digest[:16] + "/" + PurePosixPath(self.name).name

    def entry(self) -> dict[str, str]:
        return {key: str(getattr(self, key)) for key in FIELDS}


# What the manifest says of each file: every field before its content.
FIELDS = tuple(item.name for item in fields(Kept) if item.name not in LEFT_OUT)


@dataclass
class State:
    """What this turn started with, and whether it worked since."""

    items: list[Kept] = field(default_factory=list)
    # False once it is known that the turn used no tool.
    worked: bool = True


def of(tools: Any) -> State:
    found = getattr(tools, "kept_work", None)
    if not isinstance(found, State):
        found = State()
        try:
            tools.kept_work = found
        except AttributeError:
            pass
    return found


def worked(tools: Any, calls: int) -> None:
    """Say how many tool calls the turn has made so far."""
    of(tools).worked = calls != 0


def waits(tools: Any, path: str, content: bytes | None) -> bool:
    """Whether this workspace file is an earlier turn's change, as it was put
    in place, that this turn does not ask the approval of: the turn did no
    work, the file still does not open, or the change waits already."""
    if content is None:
        return False
    state = of(tools)
    return any(
        item.path == path
        and not item.aside
        and (not state.worked or item.reason in (UNREADABLE, WAITING))
        and item.digest == workspace_copies.digest(content)
        for item in state.items
    )


def told(tools: Any, digest: str) -> bool:
    """Whether an earlier turn told the person that these very bytes were not
    applied for what they broke: written again, they were asked for."""
    return any(
        item.reason == BROKE and item.digest == digest for item in of(tools).items
    )


def _failed(event: str, error: BaseException) -> None:
    log.warning(json.dumps({"event": event, "error": type(error).__name__}))


# ---- the start of a turn ------------------------------------------------------


async def begin(
    execution: Any, workspace: Any, tools: Any, earlier: Any = None
) -> None:
    """Put back what the conversation's latest turn left. earlier: the member's
    sessions before this one in the conversation, latest first."""
    from services.orchestrator import work_save
    from services.orchestrator.code_workspace import work_carry_enabled

    if not work_save.enabled() or not work_carry_enabled():
        return
    try:
        async with asyncio.timeout(BEGIN_SECONDS):
            await _begin(execution, workspace, tools, earlier)
    except Exception as error:  # noqa: BLE001 - the turn works with what it has
        _failed("kept_work_unread", error)


async def _read(workspace: Any, path: str) -> bytes:
    result = await workspace.invoke("read_file_bytes", {"path": path}, CALL_SECONDS)
    if result.get("error"):
        raise ValueError(str(result["error"])[:80])
    return base64.b64decode(result["content"], validate=True)


def _listed(raw: bytes) -> list[Kept]:
    """The files of a manifest; an entry that is not one is left out (the
    workspace is not trusted: a command may have written there)."""
    value = json.loads(raw)
    listed = value.get("files") if isinstance(value, dict) else None
    found: list[Kept] = []
    for item in listed if isinstance(listed, list) else []:
        given = [item.get(key) for key in FIELDS] if isinstance(item, dict) else []
        texts = [text for text in given if isinstance(text, str)]
        if len(texts) != len(FIELDS):
            continue
        name, path, digest, base, reason, file_id = texts
        kept = Kept(name, path, digest, base, reason, file_id)
        if (
            use_evidence.relative(kept.path) == kept.path
            and use_evidence.relative(kept.name) == kept.name
            and not use_evidence.harness_file(kept.path)
            and len(kept.digest) == 64
            and set(kept.digest) <= set("0123456789abcdef")
        ):
            found.append(kept)
    return found[:KEPT_FILES]


async def _begin(execution: Any, workspace: Any, tools: Any, earlier: Any) -> None:
    from services.orchestrator import work_save

    metadata = workspace.metadata()
    start = workspace_copies.start_state(workspace)
    if start is None:
        return
    if not metadata.get("carried"):
        carries = [
            workspace.carry_of(
                execution.broker.org,
                execution.broker.project,
                str(place["session"]),
                str(place["workspace"]),
            )
            for place in (earlier if isinstance(earlier, list) else [])
        ]
        held = bool(carries) and await workspace.restore_area(carries, AREA)
    else:
        held = MANIFEST in start
    listed = _listed(await _read(workspace, MANIFEST)) if held else []
    waiting = await _answers(execution, listed)
    if not listed and not waiting:
        return
    existing = await work_save.project_file_paths(execution)
    places = {str(entry["file_id"]): key for key, entry in existing.items()}
    names = {str(entry["relative_path"]): entry for entry in existing.values()}
    state = of(tools)
    for item in [*listed, *waiting]:
        if not item.path:
            # The store's own copy: under the file's folder, as a base file is.
            item.path = places.get(item.file_id, "")
            item.base = str(existing.get(item.path, {}).get("sha256") or "")
        key = places.get(item.file_id) if item.base else None
        entry = existing[key] if key else names.get(item.name)
        if entry is not None and entry.get("sha256") == item.digest:
            continue
        try:
            if not item.content:
                item.content = await _read(workspace, item.store)
            if workspace_copies.digest(item.content) != item.digest:
                raise ValueError("kept_bytes_changed")
            if key and item.path not in start:
                # Another session: its base files are under their folder.
                item.path = key
            await _place(execution, workspace, item, entry, start)
        except Exception as error:  # noqa: BLE001 - the others are still put back
            _failed("kept_work_unread", error)
            continue
        state.items.append(item)
    workspace.save(dict(workspace.metadata(), start=start))
    log.warning(
        json.dumps(
            {
                "event": "kept_work_resumed",
                "files": len(state.items),
                "in_place": sum(not item.aside for item in state.items),
                "aside": sorted({item.aside for item in state.items if item.aside}),
                "another_session": not metadata.get("carried"),
            }
        )
    )


async def _answers(execution: Any, listed: list[Kept]) -> list[Kept]:
    """What the person answered since to the changes that waited, and the
    changes of this conversation that wait with no copy in the workspace
    (another machine ran the turn, or its copy expired)."""
    from services.orchestrator import waiting_changes

    known = await waiting_changes.states(execution)
    if known is None:
        return []
    for item in listed:
        if item.reason != WAITING:
            continue
        # The latest first (Proposals.listing).
        now = next(
            (
                found["state"]
                for found in known.values()
                if (found["file_id"], found["sha256"]) == (item.file_id, item.digest)
            ),
            EXPIRED,
        )
        if now == DECLINED:
            item.reason = DECLINED
        elif now == "replaced":
            item.aside = now
        elif now != WAITING:
            # Asked again when this turn ends, if the file is still the same.
            item.reason = EXPIRED
    held = {
        item.file_id for item in listed if item.reason != DECLINED and not item.aside
    }
    missing = []
    for identifier, found in known.items():
        if (
            found["state"] != WAITING
            or found["conversation_id"] != execution.session.get("conversation_id")
            or found["file_id"] in held
        ):
            continue
        try:
            content = await execution.broker.proposed(
                identifier, execution.session["effective_limits"]["expanded_bytes"]
            )
        except Exception as error:  # noqa: BLE001 - the others are still put back
            _failed("kept_work_unread", error)
            continue
        missing.append(
            Kept(
                str(found["path"]),
                "",
                str(found["sha256"]),
                "",
                WAITING,
                str(found["file_id"]),
                content,
            )
        )
    return missing


async def _place(
    execution: Any,
    workspace: Any,
    item: Kept,
    entry: Mapping[str, Any] | None,
    start: dict[str, str],
) -> None:
    """Put one kept file in place, or leave it aside and give its place back to
    the project's version. start then says that place holds the project's
    version, so that the kept change is this turn's own."""
    current = str(entry.get("sha256") or "") if entry is not None else ""
    if item.aside:
        pass
    elif item.reason in (DECLINED, BROKE):
        item.aside = item.reason
    elif item.base and entry is None:
        item.aside = "file_removed"
    elif current != item.base:
        item.aside = "changed_since"
    held = start.get(item.path)
    if not item.aside:
        # Later bytes an unfinished turn of the same session left there stay.
        if held in (None, current):
            await workspace.write_bytes(item.path, item.content, CALL_SECONDS)
        start.pop(item.path, None)
        if item.base:
            start[item.path] = item.base
    elif held == item.digest and entry is not None:
        content = await execution.broker.content(
            str(entry["file_id"]),
            str(entry["version_id"]),
            execution.session["effective_limits"]["expanded_bytes"],
        )
        await workspace.write_bytes(item.path, content, CALL_SECONDS)
        start[item.path] = workspace_copies.digest(content)


def context(tools: Any) -> dict[str, Any]:
    """What the writer is told of the kept work, for its workspace context; {}
    when there is none."""
    items = of(tools).items
    if not items:
        return {}
    return {
        "kept_work": {
            "about": ABOUT,
            "files": [
                {
                    "file": item.name,
                    "path": item.store if item.aside else item.path,
                    "state": ASIDE[item.aside]
                    if item.aside
                    else UNFINISHED
                    if item.reason == UNREADABLE
                    else ALREADY_WAITING
                    if item.reason == WAITING
                    else IN_PLACE,
                }
                for item in items
            ],
        }
    }


# ---- the end of a turn --------------------------------------------------------


async def record(
    execution: Any,
    workspace: Any,
    tools: Any,
    report: dict[str, Any],
    contents: Mapping[str, bytes],
) -> None:
    """Keep what this turn changed and the project does not hold, with what an
    earlier one left and still stands. report["kept"] then names the files the
    person is told of (file_states.py)."""
    from services.orchestrator.code_workspace import work_carry_enabled

    if not work_carry_enabled():
        return
    try:
        async with asyncio.timeout(RECORD_SECONDS):
            await _record(execution, workspace, tools, report, contents)
    except Exception as error:  # noqa: BLE001 - the answer says what was not saved
        _failed("kept_work_unwritten", error)


async def _changes(
    execution: Any, report: Mapping[str, Any], proposals: Mapping[str, bytes]
) -> tuple[list[Kept], set[str]]:
    """The changes of this turn that were not applied, and the names of the
    files the project now holds as this turn wrote them. proposals: the new
    versions still held when an exception ended the turn."""
    from services.orchestrator import examiner_turn, work_save

    held = {
        str(entry["path"])
        for key in ("saved", "saved_modified", "unchanged")
        for entry in report.get(key) or []
    }
    found: dict[str, Kept] = {}
    for change in report.get("changes") or []:
        name, content = str(change.get("path") or ""), change.get("content")
        if change["state"] == "applied":
            held.add(name)
        elif name and isinstance(content, bytes):
            found[name] = Kept(
                name,
                str(change["workspace_path"]),
                workspace_copies.digest(content),
                str(change["base"]),
                str(change["reason"]),
                str(change["file_id"]),
                content,
            )
    # New versions published over a project file, held for their approval when
    # the turn ends (examiner_govern.propose). Without the examiner they were
    # asked for while the turn ran, and the writer had the answer.
    collector = (
        examiner_turn.current.get()
        if examiner_turn.governing.get() is not None
        else None
    )
    versions = {
        **{name: (content, TURN_FAILED) for name, content in proposals.items()},
        **{
            name: (change.content, change.reason)
            for name, change in (
                collector.changes if collector is not None else {}
            ).items()
            if change.state != "applied"
        },
    }
    versions = {
        name: version
        for name, version in versions.items()
        if name not in found and name not in held
    }
    if versions:
        existing = await work_save.project_file_paths(execution)
        for key, entry in existing.items():
            name = str(entry["relative_path"])
            if name in versions:
                content, reason = versions[name]
                found[name] = Kept(
                    name,
                    key,
                    workspace_copies.digest(content),
                    str(entry.get("sha256") or ""),
                    reason,
                    str(entry["file_id"]),
                    content,
                )
    return [item for item in found.values() if item.reason not in NEVER], held


async def _record(
    execution: Any,
    workspace: Any,
    tools: Any,
    report: dict[str, Any],
    contents: Mapping[str, bytes],
    proposals: Mapping[str, bytes] | None = None,
) -> None:
    from services.orchestrator import waiting_changes

    state = of(tools)
    items, held = await _changes(execution, report, proposals or {})
    held.update(
        str(receipt["relative_path"])
        for receipt in getattr(tools, "deliverables", None) or []
        if isinstance(receipt, dict) and receipt.get("relative_path")
    )
    named = {item.name for item in items}
    # The project's version left as it is: it takes nothing from a copy that
    # stays aside, which the person can still ask for.
    untouched = {str(entry["path"]) for entry in report.get("unchanged") or []}
    for item in state.items:
        settled = held - untouched if item.aside else held
        if item.name in named or item.name in settled or item.aside == "file_removed":
            continue
        now = contents.get(item.path)
        if (
            not item.aside
            and now is not None
            and workspace_copies.digest(now) != item.digest
        ):
            # The turn put the file back as the project holds it.
            if item.reason == WAITING and workspace_copies.digest(now) == item.base:
                await waiting_changes.withdraw(tools, item.name, item.file_id, now)
            continue
        items.append(item)
    if not items and not state.items:
        return
    kept: list[Kept] = []
    size = 0
    for item in items:
        size += len(item.content)
        if len(item.content) > FILE_BYTES or size > KEPT_BYTES:
            log.warning(json.dumps({"event": "kept_work_too_large"}))
            size -= len(item.content)
        elif len(kept) < KEPT_FILES:
            kept.append(item)
    before = {item.store for item in state.items}
    for item in kept:
        if item.store not in before:
            await workspace.write_bytes(item.store, item.content, CALL_SECONDS)
    manifest = json.dumps({"files": [item.entry() for item in kept]})
    await workspace.write_bytes(MANIFEST, manifest.encode(), CALL_SECONDS)
    report["kept"] = kept
    stale = sorted(before - {item.store for item in kept})
    if stale:
        folders = " ".join(str(PurePosixPath(path).parent) for path in stale)
        await workspace.invoke(
            "run_command",
            {"command": "rm -rf " + folders, "timeout_seconds": 10, "memory_mb": 128},
            CALL_SECONDS,
        )
    log.warning(
        json.dumps(
            {
                "event": "kept_work",
                "files": len(kept),
                "reasons": sorted({item.reason for item in kept}),
            }
        )
    )


async def rescue(
    execution: Any,
    workspace: Any,
    tools: Any,
    base: Any,
    proposals: Mapping[str, bytes],
) -> None:
    """Keep what a turn an exception ended had changed or made: nothing of it
    was saved, and nobody was asked. proposals: the versions it held."""
    from services.orchestrator import work_save

    if not work_save.enabled():
        return
    try:
        async with asyncio.timeout(RECORD_SECONDS):
            report, contents = await work_save.unsaved(
                execution, workspace, tools, base, TURN_FAILED
            )
            await _record(execution, workspace, tools, report, contents, proposals)
    except Exception as error:  # noqa: BLE001 - the turn's own end goes on
        _failed("kept_work_unwritten", error)
