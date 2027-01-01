"""The earlier versions of the files a conversation delivered: told to the
writer and to the examiner, read with the tools they already have, put back
exactly.

The project keeps every version of a file, but a turn was given the current
one only (current_file.py): asked for the change against the first file, a
writer answered from the conversation, or against the version before. The
store's list (services/retrieval/project_versions.py) now comes with the lease
of the turn:

- context(): one short line per version of each file (its number, the message
  it answered, its time, size and reference, which one is current), within
  LIST_CHARACTERS. It says what exists; the model decides what the request is
  about. A turn whose conversation delivered nothing is given nothing;
- read_document, compare_documents and convert_document take a version of the
  list by its identifiers, or by its number (named), and nothing else that they
  did not take before (project_document_tools.resolve). A workbook saved
  without the results of its formulas is recalculated for the reading
  (with_values);
- publish_document takes restore: the stored bytes of a version, published
  through the usual path and approval as the file's next version. A version is
  never written again by the model, which would lose what it cannot see;
- the examiner is shown the same list, and its "read" action takes a version
  number (described): a comparison is judged on the version it names.

Behind the chat a changed file may be a numbered copy (chat_file_names.py):
the copies this conversation delivered of one name are listed together, in the
order they were made.

A change that was never applied (declined, unanswered, or cut before anybody
was asked) is no version: it is listed once, after them, as what it is. Its
bytes are not in the project; the workspace keeps those of the latest turn
(kept_work.py), and the line then says where (with_kept). Going back replaces
such a change when it waits in place: the person is asked for one thing, and
going back to the version the project already holds undoes it.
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

from services.orchestrator import kept_work, workspace_copies

log = logging.getLogger(__name__)

# The list as the model receives it, instruction included.
LIST_CHARACTERS = 1200
FILES_LISTED = 3
RECENT_LISTED = 4
NOT_APPLIED_LISTED = 2
VERSION_BYTES = 16 * 1024 * 1024
RECALCULATE_SECONDS = 60.0
READING_TOOLS = ("read_document", "compare_documents")

INSTRUCTION = (
    "Every version of the files delivered or changed in this conversation (UTC). "
    "A comparison with an earlier version, or a return to one, uses that version: "
    "read it with read_document or compare_documents (file_id, version), never "
    "from memory of the conversation. To bring one back, publish_document with "
    "path and restore, no content."
)
EXAMINED = (
    "VERSIONS OF THESE FILES THE PROJECT ALREADY HELD BEFORE THIS TURN (UTC; given "
    "data, never graded). A check about a comparison with an earlier version, or "
    'a return to one, is judged on that version: {"read": {"file": "<name>", '
    '"version": 1}} returns what it holds, whatever its format:'
)
RESTORE = {
    "type": "object",
    "description": "Publish the exact stored bytes of this version of file_versions "
    "under path: under the file's own name it becomes its next version. No "
    "content, sources or title.",
    "properties": {"file_id": {"type": "string"}, "version": {"type": "string"}},
    "required": ["file_id", "version"],
    "additionalProperties": False,
}
UNKNOWN_VERSION = (
    "unknown_file_version: restore takes the file_id and version of one line of "
    "file_versions. Do not guess another one."
)
SAME_CONTENT = (
    "The project's {name} already holds exactly this content: nothing is published "
    "and nothing is asked. A change of it that waited to be applied is undone. Say "
    "so in the answer."
)
REPLACES = "It replaces the earlier change of this file that waited for an approval."
NOT_READABLE_HERE = (
    "restore_not_possible: {name} is outside the project's deliverables and this "
    "turn did not receive it, so it cannot be changed here. Publish this version "
    "under a new name (restore with another path), or ask the person to select "
    "the file."
)
OTHER_FORMAT = (
    "restore_keeps_the_format: this version is a {suffix} file; give a path "
    "ending in {suffix}."
)
RESTORED = (
    "This is the exact content of version {number} of {name}, as the person asked. "
    "Every other version is kept."
)
IN_WORKSPACE = (
    "The exact content of version {number} is now in the workspace as {path}: it is "
    "saved as the next version of {name} when the turn ends, once the person "
    "approves the overwrite. Do not change it."
)
KEPT_SOURCES = (
    "{count} of the declared sources are versions of files this conversation "
    "delivered: the project already keeps them, they are not declared."
)
OUTCOMES = {
    "declined": "declined by the person",
    "never_asked": "never proposed to the person",
    "awaiting_approval": "still awaiting the person's approval",
    "file_changed": "not written, the file changed after it was proposed",
    "rights_changed": "not written, the person's rights or the rules changed",
}


@dataclass(frozen=True)
class Version:
    """One version of a file, as the store describes it."""

    number: int
    name: str
    file_id: str
    folder_id: str
    version_id: str
    created_at: str
    size_bytes: int
    sha256: str
    made_by: str | None
    message: int | None
    current: bool
    kept: bool

    def line(self, *, ids: bool, copies: bool) -> str:
        said = [f"message {self.message}"] if self.message else []
        said += [moment(self.created_at), f"{self.size_bytes} bytes"]
        if copies:
            said.insert(0, self.name)
        if self.made_by == "other_conversation":
            said.append("made in another conversation")
        elif self.made_by == "person":
            said.append("the person's own")
        if self.current:
            said.append("current")
        if not self.kept:
            said.append("no longer kept")
        elif ids:
            said.append(
                f"file_id {self.file_id} version {self.version_id}"
                if copies
                else self.version_id
            )
        return f"{self.number}: " + ", ".join(said)


@dataclass
class File:
    """A file with its versions in order; behind the chat, the copies of one
    name together (each version names its own file)."""

    versions: list[Version]
    # Proposed over this file in this conversation and never applied.
    not_applied: list[dict[str, Any]] = field(default_factory=list)
    # Versions before the first one listed that the project no longer holds.
    cut: bool = False

    @property
    def latest(self) -> Version:
        return self.versions[-1]

    @property
    def names(self) -> set[str]:
        return {version.name for version in self.versions}

    def lines(self, recent: int, *, ids: bool) -> list[str]:
        """The first version and the recent ones, the number left out said."""
        copies = len({version.file_id for version in self.versions}) > 1
        first, rest = self.versions[0], self.versions[1:]
        shown, left = rest[-recent:], rest[: max(0, len(rest) - recent)]
        lines = ["earlier versions are no longer kept"] if self.cut else []
        lines.append(first.line(ids=ids, copies=copies))
        if left:
            # The store gives the most recent ones of a very long history.
            start, end = first.number + 1, left[-1].number
            span = f"version {end}" if start == end else f"versions {start} to {end}"
            some = f" from {left[0].number}" if left[0].number > start else ""
            lines.append(
                f"({end - first.number} not shown: {span}, read with the number as "
                f"version{some})"
            )
        lines += [version.line(ids=ids, copies=copies) for version in shown]
        for item in self.not_applied[-NOT_APPLIED_LISTED:]:
            said = [f"message {item['message']}"] if item.get("message") else []
            said += [moment(item["created_at"])] if item.get("created_at") else []
            said.append(f"{item['size_bytes']} bytes")
            if item.get("over"):
                said.append(f"made from version {item['over']}")
            said.append(OUTCOMES.get(item["outcome"], "its approval expired"))
            waiting = item["outcome"] == "awaiting_approval"
            if waiting and ids and item.get("waits"):
                where = (
                    f"in place in the workspace at {item['path']}, its card is with "
                    "the person"
                )
            elif waiting:
                where = "its card is with the person"
            elif ids and item.get("waits"):
                where = (
                    f"in place in the workspace at {item['path']}, asked when this "
                    "turn ends"
                )
            elif ids and item.get("path"):
                where = f"its content is in the workspace at {item['path']}"
            else:
                where = "the project does not hold its content"
            lines.append("never applied: " + ", ".join(said) + "; " + where)
        return lines

    def waiting(self) -> bool:
        """Whether a change of this file is in place, to be asked."""
        return any(item.get("waits") for item in self.not_applied)


@dataclass
class FileVersions:
    """The files a conversation delivered, the most recent first."""

    files: list[File]
    broker: Any = None

    def context(self) -> dict[str, Any]:
        """What the writer receives: as many files, then as many recent
        versions of each, as LIST_CHARACTERS hold (at least the last file)."""
        value: dict[str, Any] = {}
        for shown in range(min(FILES_LISTED, len(self.files)), 0, -1):
            for recent in range(RECENT_LISTED, 0, -1):
                value = self._listed(shown, recent)
                if len(json.dumps(value)) <= LIST_CHARACTERS:
                    return value
        return value

    def _listed(self, shown: int, recent: int) -> dict[str, Any]:
        files = [
            {
                "file": file.latest.name,
                **(
                    {"file_id": file.latest.file_id}
                    if len({version.file_id for version in file.versions}) == 1
                    else {}
                ),
                "versions": file.lines(recent, ids=True),
            }
            for file in self.files[:shown]
        ]
        left = len(self.files) - shown
        return {
            "instruction": INSTRUCTION,
            "files": files,
            **({"files_not_shown": left} if left else {}),
        }

    def fact(self) -> str:
        """The same list as the examiner's judge reads it."""
        lines = [EXAMINED]
        for file in self.files[:FILES_LISTED]:
            lines.append(f"{file.latest.name}:")
            lines += [f"- {line}" for line in file.lines(RECENT_LISTED, ids=False)]
        return "\n".join(lines)

    def find(self, file_id: object, version_id: object) -> Version | None:
        """The version these identifiers name, among those still kept."""
        for file in self.files:
            for version in file.versions:
                if (
                    version.kept
                    and version.file_id == str(file_id)
                    and version.version_id == str(version_id)
                ):
                    return version
        return None

    def numbered(self, file_id: object, number: object) -> Version | None:
        """The version of a listed file by its number in the list."""
        if isinstance(number, bool) or not str(number).isdecimal():
            return None
        for file in self.files:
            if any(version.file_id == str(file_id) for version in file.versions):
                return next(
                    (
                        version
                        for version in file.versions
                        if version.kept and version.number == int(str(number))
                    ),
                    None,
                )
        return None

    def with_kept(self, items: list[Any]) -> None:
        """Say of each change kept from an earlier turn (kept_work.Kept) where
        its bytes are, on the line of its proposal, or on a line of its own
        when the person was never asked."""
        for item in items:
            file = next(
                (
                    file
                    for file in self.files
                    if any(version.file_id == item.file_id for version in file.versions)
                ),
                None,
            )
            if file is None or item.digest in {v.sha256 for v in file.versions}:
                continue
            found = next(
                (p for p in file.not_applied if p.get("sha256") == item.digest), None
            )
            if found is None:
                over = [v.number for v in file.versions if v.sha256 == item.base]
                found = dict(
                    over=over[-1] if over else None,
                    size_bytes=len(item.content),
                    outcome="never_asked",
                    sha256=item.digest,
                )
            else:
                file.not_applied.remove(found)
            waits = not item.aside
            file.not_applied.append(
                dict(found, waits=waits, path=item.path if waits else item.store)
            )

    def of(self, version: Version) -> File:
        return next(file for file in self.files if version in file.versions)

    async def described(self, action: dict[str, Any]) -> str:
        """What a version holds, for the examiner's "read" action: a text file
        by its lines, any other by the readers of provided files."""
        from services.orchestrator import examiner_observe

        wanted = str(action.get("file") or "").strip()
        base = PurePosixPath(wanted).name
        found = [
            version
            for exact in (True, False)
            for file in self.files
            if (wanted in file.names if exact else base in map(_name, file.names))
            for version in file.versions
            if str(version.number) == str(action.get("version")) and version.kept
        ]
        if not found:
            return "[no such version: name the file and the number the list gives]"
        version = found[0]
        try:
            content = await self.bytes_of(version)
        except Exception as error:  # noqa: BLE001 - said to the judge, never raised
            from services.orchestrator.examiner import cause_of

            return f"[this version could not be read here ({cause_of(error)})]"
        head = f"VERSION {version.number} (as the project keeps it) of "
        if examiner_observe.kind_of(version.name) == "file":
            first, last = action.get("from"), action.get("to")
            text = action.get("find")
            return head + await asyncio.to_thread(
                examiner_observe.read_text,
                version.name,
                content,
                first if type(first) is int and first > 0 else None,
                last if type(last) is int and last > 0 else None,
                text if isinstance(text, str) and text else None,
            )
        observed = await examiner_observe.provided(version.name, content)
        return head + observed.text

    async def bytes_of(self, version: Version) -> bytes:
        """The stored bytes, by the project's own route, checked."""
        raw = bytes(
            await self.broker.content(
                version.file_id, version.version_id, VERSION_BYTES
            )
        )
        if hashlib.sha256(raw).hexdigest() != version.sha256:
            raise ValueError("version_bytes_mismatch")
        return raw


def _name(path: str) -> str:
    return PurePosixPath(path).name


def moment(value: object) -> str:
    """2026-01-31 09:05, from the store's own timestamps."""
    return str(value)[:16].replace("T", " ")


def given(
    listed: object,
    broker: Any,
    *,
    copies: bool = False,
    answers: list[str] | None = None,
) -> FileVersions | None:
    """The list of the turn from what its lease carried, None when this
    conversation delivered nothing. copies: behind the chat, the numbered
    copies of one name are one file. answers: the conversation's answers, which
    place a version whose turn the store does not know."""
    from services.orchestrator.chat_file_names import original_name

    files: list[File] = []
    families: dict[str, File] = {}
    for item in listed if isinstance(listed, list) else []:
        last = item["versions"][-1]["number"] if item["versions"] else 0
        versions = [
            Version(
                entry["number"],
                item["name"],
                item["file_id"],
                item["folder_id"],
                entry["version_id"],
                entry["created_at"],
                entry["size_bytes"],
                entry["sha256"],
                entry["made_by"],
                entry["message"]
                or answered(answers or [], entry.get("deliverable_id")),
                entry["number"] == last,
                entry["kept"],
            )
            for entry in item["versions"]
        ]
        if not versions:
            continue
        key = original_name(item["name"]) if copies else item["file_id"]
        if key in families:
            families[key].versions += versions
            families[key].not_applied += item["not_applied"]
            families[key].cut |= item["cut"]
            continue
        families[key] = File(versions, list(item["not_applied"]), item["cut"])
        files.append(families[key])
    for file in files:
        if len({version.file_id for version in file.versions}) > 1:
            in_order = sorted(file.versions, key=lambda version: version.created_at)
            file.versions = [
                Version(
                    **{
                        **version.__dict__,
                        "number": number,
                        "current": number == len(in_order),
                    }
                )
                for number, version in enumerate(in_order, 1)
            ]
            # Numbers of one copy say nothing in the list of them all.
            file.not_applied = [dict(item, over=None) for item in file.not_applied]
    return FileVersions(files, broker) if files else None


def answered(answers: list[str], deliverable: object) -> int | None:
    """The place of the answer that first linked this deliverable."""
    if not deliverable:
        return None
    link = f"/deliverables/{deliverable}/"
    return next(
        (place for place, answer in enumerate(answers, 1) if link in answer), None
    )


def of(tools: Any) -> FileVersions | None:
    found = getattr(tools, "file_versions", None)
    return found if isinstance(found, FileVersions) else None


def delivered_here(tools: Any, folder_id: str, path: str) -> bool:
    """Whether this conversation delivered or changed the file of this place."""
    versions = of(tools)
    return versions is not None and any(
        (file.latest.folder_id, file.latest.name) == (folder_id, path)
        for file in versions.files
    )


def offer(tools: Any) -> dict[str, Any]:
    """The part of the turn's context that holds the list, {} without one. The
    reading tools are then offered by every group that delivers files, and the
    publication takes a version to put back: a turn with no delivered file
    keeps its declarations as they are."""
    listed = of(tools)
    selection = getattr(tools, "selection", None)
    if listed is None or selection is None:
        return {}
    listed.with_kept(kept_work.of(tools).items)
    for group, names in list(selection.groups.items()):
        if "publish_document" in names and group != "remote":
            for name in READING_TOOLS:
                selection.reach(group, name)
    function = selection.catalog["publish_document"]["function"]
    function["parameters"]["properties"]["restore"] = RESTORE
    value = listed.context()
    log.info(
        json.dumps(
            {
                "event": "file_versions_listed",
                "files": len(listed.files),
                "versions": sum(len(file.versions) for file in listed.files),
                "characters": len(json.dumps(value)),
            }
        )
    )
    return {"file_versions": value}


# ---- the tools ---------------------------------------------------------------------


def named(tools: Any, tool: str, value: Any) -> Any:
    """The arguments of a document tool with a version given by its number in
    the list replaced by its identifiers."""
    listed = of(tools)
    if listed is None or not isinstance(value, dict):
        return value

    def one(item: Any) -> Any:
        if not isinstance(item, dict):
            return item
        version = listed.numbered(item.get("file_id"), item.get("version"))
        if version is None:
            return item
        return dict(item, file_id=version.file_id, version=version.version_id)

    if tool in {"read_document", "convert_document"}:
        return one(value)
    if tool == "compare_documents":
        return dict(
            value,
            **{side: one(value[side]) for side in ("left", "right") if side in value},
        )
    return value


def undeclared(
    tools: Any, sources: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], str]:
    """The sources a publication may declare, and what is said of the others:
    the store only records the session's own base files as sources, and a
    version of a delivered file is already the project's."""
    listed = of(tools)
    if listed is None:
        return sources, ""
    base = tools.execution.session["base_file_versions"]
    kept = [
        source
        for source in sources
        if dict(file_id=source["file_id"], version_id=source["version"]) in base
        or listed.find(source["file_id"], source["version"]) is None
    ]
    left = len(sources) - len(kept)
    return kept, KEPT_SOURCES.format(count=left) if left else ""


async def with_values(
    tools: Any, resolved: dict[str, Any], timeout: float
) -> dict[str, Any]:
    """A workbook of the list with the results of its formulas: one that was
    saved without them (a script's) is recalculated for this reading, the
    stored file unchanged. Any other input as it is."""
    from services.orchestrator import spreadsheet_values
    from services.orchestrator.terminal_client import VerifiedDocument

    listed = of(tools)
    if (
        listed is None
        or resolved.get("extension") != ".xlsx"
        or listed.find(resolved["file_id"], resolved["version"]) is None
    ):
        return resolved
    raw = base64.b64decode(resolved["content"])
    document = await spreadsheet_values.computed(
        tools,
        VerifiedDocument(raw, b"", hashlib.sha256(raw).hexdigest()),
        from_workspace=False,
        seconds=min(RECALCULATE_SECONDS, timeout / 2),
    )
    if document.content == raw:
        return resolved
    return dict(resolved, content=base64.b64encode(document.content).decode())


async def restore(tools: Any, value: dict[str, Any], timeout: float) -> dict[str, Any]:
    """publish_document with restore: the stored bytes of a listed version,
    published as they are. Under the file's own name they are its next version,
    with the approval any new version needs; under another name, a new file."""
    from packages.doc_render.figures import measure
    from packages.text_deliverables import visible_text
    from services.orchestrator import deliverable_check, document_quotes
    from services.orchestrator import project_document_tools as documents
    from services.orchestrator.file_results import project_deliverable_links
    from services.orchestrator.terminal_client import VerifiedDocument
    from services.orchestrator.work_save import project_file_paths
    from services.retrieval.project_files import reopen_artifact

    deadline = time.monotonic() + timeout
    listed = of(tools)
    asked = value["restore"]
    if isinstance(asked, str):
        try:
            asked = json.loads(asked)
        except ValueError:
            asked = None
    asked = asked if isinstance(asked, dict) else {}
    version = None
    if listed is not None:
        version = listed.find(asked.get("file_id"), asked.get("version"))
        version = version or listed.numbered(asked.get("file_id"), asked.get("version"))
    if listed is None or version is None:
        raise ValueError(UNKNOWN_VERSION)
    execution = tools.execution
    await execution.check()
    resolved = await documents.resolve(
        execution,
        dict(file_id=version.file_id, version=version.version_id),
        versions=listed,
    )
    raw = base64.b64decode(resolved["content"])
    suffix = PurePosixPath(version.name).suffix.lower()
    file = listed.of(version)
    target = file.latest
    given_path = str(value.get("path") or target.name)
    own = given_path in file.names or _name(given_path) in map(_name, file.names)
    folder = await documents.deliverables_folder_of(execution)
    folder_id = str(folder["id"])
    if own:
        path = PurePosixPath(target.name)
        existing = await project_file_paths(execution, target.folder_id)
        now = existing.get(f"{target.folder_id}/{target.name}")
        if now is not None and now.get("sha256") == version.sha256:
            await _undone(tools, target, raw, deadline)
            return dict(
                unchanged=target.name, note=SAME_CONTENT.format(name=target.name)
            )
        if target.folder_id != folder_id:
            return await _in_workspace(tools, version, target, raw, deadline)
        # The file this publication is the next version of, whatever the
        # request's words (project_document_tools.revision_target).
        tools.turn_files[str(path)] = target.name
    else:
        path = await documents.named_in_project(
            execution, documents.deliverable_path(given_path), folder
        )
        if path.suffix != suffix:
            raise ValueError(OTHER_FORMAT.format(suffix=suffix))
        existing = await project_file_paths(execution, folder_id)
    preview = await asyncio.to_thread(reopen_artifact, raw, suffix)
    document = VerifiedDocument(raw, preview, hashlib.sha256(raw).hexdigest())
    revises = tools.revises_delivered
    # A new name is a new file, even in a turn that changes a delivered one.
    tools.revises_delivered = revises and own
    try:
        delivery = await documents.deliver(
            tools,
            document,
            path,
            folder,
            existing,
            "regenerated" if own else "created",
            [],
            deadline,
        )
    finally:
        tools.revises_delivered = revises
    said = RESTORED.format(number=version.number, name=version.name)
    if own and file.waiting():
        said += " " + REPLACES
    if isinstance(delivery, dict):
        # Declined: nothing was put back. Held: it is, once approved.
        if delivery.get("not_published"):
            return delivery
        return dict(delivery, note=f"{delivery.get('note', '')} {said}".strip())
    receipt, note, revised = delivery
    documents.record_delivery(tools, receipt, path, revised)
    shown = ""
    if not documents.image_output(dict(path=str(path))):
        shown = deliverable_check.shown_text(
            None, suffix, raw, visible_text(preview.decode("utf-8", "replace"), suffix)
        )
        document_quotes.add_built(shown)
    # Measures of another file of this turn say nothing of this one.
    tools.file_measures = None
    length = documents.measured_length(tools, suffix, raw)
    figures = await asyncio.to_thread(measure, raw, suffix, length.get("pages"))
    if figures:
        held = getattr(tools, "file_figures", None)
        tools.file_figures = {
            **(held if isinstance(held, dict) else {}),
            str(receipt.get("relative_path") or path): figures,
        }
    return dict(
        deliverable=receipt,
        text=project_deliverable_links(
            receipt, execution.broker.org, execution.broker.project
        ),
        **(dict(file_text=documents.bounded_file_text(shown)) if shown else {}),
        file_version_ids=[receipt["file_version_id"]],
        read_input=dict(file_id=receipt["id"], version=receipt["file_version_id"]),
        note=f"{note.get('note', '')} {said}".strip(),
        **(dict(length=length) if length else {}),
    )


async def _copies(tools: Any, target: Version, raw: bytes, deadline: float) -> None:
    """Every copy the workspace has of this file takes these bytes: one left
    with another change would be saved over them when the turn ends."""
    paths = workspace_copies.paths_of(
        tools, target.folder_id, target.name, PurePosixPath(target.name)
    )
    result = await tools.workspace.invoke(
        "update_copies",
        {"paths": paths, "content": base64.b64encode(raw).decode()},
        max(1.0, deadline - time.monotonic()),
    )
    if result.get("error"):
        raise ValueError(str(result["error"])[:200])


async def _undone(tools: Any, target: Version, raw: bytes, deadline: float) -> None:
    """The project already holds what is asked: a change of the file that waits,
    in the workspace or held for its approval, is not proposed any more."""
    from services.orchestrator import examiner_turn

    await _copies(tools, target, raw, deadline)
    workspace_copies.of(tools).held.discard(target.name)
    governed = examiner_turn.governing.get()
    if governed is not None:
        governed.proposals.pop(target.name, None)
    if target.name in tools.proposed:
        tools.proposed.remove(target.name)


async def _in_workspace(
    tools: Any, version: Version, target: Version, raw: bytes, deadline: float
) -> dict[str, Any]:
    """A file of the person's own folders is changed in the workspace and saved
    with its approval when the turn ends (work_save.save_modified_files), as
    any change of it is; only a file the session received is saved there."""
    if not any(
        base["file_id"] == target.file_id
        for base in tools.execution.session["base_file_versions"]
    ):
        raise ValueError(NOT_READABLE_HERE.format(name=target.name))
    path = f"{target.folder_id}/{target.name}"
    await _copies(tools, target, raw, deadline)
    await tools.workspace.write_bytes(path, raw, max(1.0, deadline - time.monotonic()))
    return dict(
        restored=dict(path=path, version=version.number),
        note=IN_WORKSPACE.format(number=version.number, path=path, name=target.name),
    )
