"""Save the new files a Work turn created into the project (option A, step A1).

At the end of a project Work turn, the files the turn created in the workspace
become project files without approval (docs/17-project-mode.md 4.5: new
deliverables within the requested task need no approval). Modified existing
project files are step A2: each one is saved as a new version only after the
owner approves the overwrite, during the turn or after it (waiting_changes.py). A project file is modified when this turn
changed its workspace copy, not when the copy an earlier turn left differs
from it (workspace_copies.py). Behind ATLAS_WORK_SAVE=1, default off.

Everything the turn made is delivered: no rule guesses which new file is the
deliverable. Production 385: a code project that asked for a data file kept
its sources back as "working files" and the person received no code. A file
the turn published is not saved a second time, and the copies of pictures
the harness itself placed in the workspace (picture_copy) are delivered only
when the turn made nothing else, so a turn never ends with nothing although
something exists.

A turn that one of its own limits stopped, or a failure of its checks, saves
what it did in the same way: its new files, and each project file it changed,
which the person is asked to approve once, as at the end of a finished turn.
The answer says that the work stopped, why, and what was verified. Two things
are not proposed there: a file the turn left in a state that does not open in
its own format (left_unreadable), and what there is no time left to ask. What
the project does not hold in the end is kept for the next turn (kept_work.py).
A turn the person stopped saves nothing: it does not come here.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import hashlib
import io
import json
import logging
import os
import tarfile
import time
import tomllib
from collections.abc import Iterable, Mapping
from pathlib import PurePosixPath
from typing import Any, NamedTuple
from uuid import uuid4

from packages.text_deliverables import (
    CODE_BASENAMES,
    CODE_MIMES,
    TEXT_CHARACTER_LIMIT,
    plain_text,
)
from services.orchestrator import (
    kept_work,
    refused_files,
    waiting_changes,
    workspace_copies,
)

IMAGE_MIMES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

MAX_SAVED_FILES = 50
# The save of the files one turn changed, together, at most.
APPROVALS_SECONDS = 300.0
# The largest page of the project listing, and the pages read at most (a
# bound far above any project the policy quotas allow).
LISTING_PAGE = 100
MAX_LISTING_PAGES = 1000
SKIP_PARTS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
}
# The folders tools fill for themselves. What is published, built elsewhere or
# handed over goes without them, save one the project itself holds: a link in an
# installed package refused the whole export (2027-01-02).
INSTALLED = sorted(SKIP_PARTS - {".git"})
SOURCES: dict[str, Any] = {"without": INSTALLED, "tracked": True}
SKIP_SUFFIXES = {".pyc", ".pyo"}


def enabled() -> bool:
    return os.environ.get("ATLAS_WORK_SAVE") == "1"


def changed(exported: Mapping[str, Any]) -> tuple[list[str], list[str], set[str]]:
    """What the workspace export lists: (new paths, modified paths, binary paths).

    A git repository created inside the workspace ("make a local git repo") is one
    new entry ending with "/": its files were never saved (staging 2026-11-13), they
    are expanded from the export archive by nested_repository_files."""
    new: list[str] = []
    modified: list[str] = []
    binary: set[str] = set()
    for change in exported.get("changes") or []:
        path = str(change["path"])
        (new if change["status"] == "A" else modified).append(path)
        if change["binary"]:
            binary.add(path)
    return new, modified, binary


def nested_repository_files(paths: list[str], contents: dict[str, bytes]) -> list[str]:
    """Replace each nested repository entry (ending "/") by its archived files.

    Only a repository created in the workspace is the user's work: a clone (it
    has a remote) is material, and saving it put 50 files of a cloned project
    into the user's project (staging 2026-11-13). The repository's own
    metadata (.git) stays out, like any skipped part.
    """
    expanded: list[str] = []
    for path in paths:
        if not path.endswith("/"):
            expanded.append(path)
            continue
        config = contents.get(path + ".git/config", b"")
        if b"[remote " in config:
            continue
        expanded += sorted(
            name
            for name in contents
            if name.startswith(path)
            and ".git" not in PurePosixPath(name[len(path) :]).parts
        )
    return expanded


def archive_files(raw: bytes) -> dict[str, bytes]:
    """Exact file bytes from the export archive, keyed by workspace path."""
    files: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
        for member in archive:
            if not member.isfile():
                continue
            stream = archive.extractfile(member)
            if stream is None:
                continue
            files[member.name] = stream.read()
    return files


def allowed_type(path: str) -> bool:
    name = PurePosixPath(path).name.lower()
    if name in CODE_BASENAMES:
        return True
    return PurePosixPath(path).suffix.lower() in CODE_MIMES


def valid_image(path: str, content: bytes) -> bool:
    suffix = PurePosixPath(path).suffix.lower()
    if suffix not in IMAGE_MIMES:
        return False
    from PIL import Image

    try:
        with Image.open(io.BytesIO(content)) as image:
            image.verify()
        return True
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return False


def office_preview(path: str, content: bytes) -> bytes | None:
    """The text preview of an office file the document reader can read, else None.

    Office files a turn built with code (a workbook written by openpyxl, a deck
    by python-pptx) are saved like the files publish_document builds, once the
    store reads them back: a workbook a script wrote stayed in the workspace
    while the answer said it was in the project (staging 360). The store names
    the formats it accepts.
    """
    suffix = PurePosixPath(path).suffix.lower()
    if suffix in IMAGE_MIMES:
        # Pictures keep their own bytes as preview (valid_image).
        return None
    try:
        # The store's own reading of the file: the preview it compares, and
        # the check it runs before it accepts the publication (staging 361: a
        # preview read another way was refused as invalid_request).
        from services.retrieval.project_files import reopen_artifact

        preview = reopen_artifact(content, suffix)
    except Exception:  # noqa: BLE001 - an unreadable file is not saved
        return None
    # A text file is its own preview: it is not an office file.
    return None if preview == content else preview


def cache_reason(path: str) -> str | None:
    """ "cache" for a file a tool keeps for itself, by its place or type."""
    if any(part in SKIP_PARTS for part in PurePosixPath(path).parts):
        return "cache"
    if PurePosixPath(path).suffix.lower() in SKIP_SUFFIXES:
        return "cache"
    return None


def tool_directories(contents: Iterable[str]) -> set[str]:
    """The workspace directories a tool keeps for itself, by the marker it
    leaves there: a cache (CACHEDIR.TAG) or a Python environment."""
    return {
        str(PurePosixPath(name).parent)
        for name in contents
        if PurePosixPath(name).name in ("CACHEDIR.TAG", "pyvenv.cfg")
    } - {"."}


def skip_reason(path: str, content: bytes) -> str | None:
    """Why a new file is not saved, or None when it is publishable. Whether
    the store then accepts what it holds is refused_files.verdict."""
    if cached := cache_reason(path):
        return cached
    if not allowed_type(path):
        if valid_image(path, content):
            return None
        if office_preview(path, content) is not None:
            return None
        from services.retrieval.project_files import PUBLICATION_MIMES

        # A file of no known format is kept when it is text by its content.
        known = PurePosixPath(path).suffix.lower() in PUBLICATION_MIMES
        if known or not plain_text(content):
            return "type"
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return "binary"
    if len(text) > TEXT_CHARACTER_LIMIT:
        return "size"
    if not text.strip():
        return "empty"
    return None


def published_here(tools: Any, path: str, content: bytes | None) -> bool:
    """Whether this turn published this workspace file with these bytes
    (project_document_tools.published_from_workspace), or a publication
    brought it to them (workspace_copies.follow)."""
    from services.orchestrator import use_evidence

    if workspace_copies.placed(tools, path, content):
        return True
    published = getattr(tools, "published_workspace_files", None)
    if not isinstance(published, dict) or content is None:
        return False
    return (
        published.get(use_evidence.relative(path))
        == hashlib.sha256(content).hexdigest()
    )


def picture_copy(tools: Any, path: str) -> bool:
    """Whether the harness placed this file in the workspace as the copy of a
    picture the turn drew (work_pictures.workspace_copies): by provenance,
    never by its name or by what the request says."""
    from services.orchestrator import use_evidence

    copies = getattr(tools, "picture_copies", None)
    return isinstance(copies, set) and use_evidence.relative(path) in copies


def only_picture_copies(tools: Any, paths: list[str], modified: list[str]) -> bool:
    """Whether the pictures the turn drew are all it made: nothing published,
    no other new file, no project file changed. They are then its result."""
    from services.orchestrator import use_evidence

    published = getattr(tools, "published_workspace_files", None)
    if getattr(tools, "deliverables", None) or published or modified:
        return False
    made = [path for path in paths if not use_evidence.harness_file(path)]
    return bool(made) and all(picture_copy(tools, path) for path in made)


def base_workspace_paths(base: Any) -> set[str]:
    """Workspace paths of the session's base files (<folder_id>/<relative_path>)."""
    paths: set[str] = set()
    for entry in base or []:
        if not isinstance(entry, dict):
            continue
        folder_id, relative = entry.get("folder_id"), entry.get("relative_path")
        if folder_id and relative:
            paths.add(str(PurePosixPath(str(folder_id)) / str(relative)))
    return paths


def base_places(base: Any) -> dict[str, str]:
    """Where the session's base files lie in the workspace, by project path."""
    places: dict[str, str] = {}
    for entry in base or []:
        if isinstance(entry, dict) and entry.get("folder_id"):
            relative = str(entry.get("relative_path") or "")
            if relative:
                places.setdefault(relative, f"{entry['folder_id']}/{relative}")
    return places


async def project_file_paths(
    execution: Any, folder_id: str | None = None
) -> dict[str, dict[str, Any]]:
    """Project files keyed by workspace path (<folder_id>/<relative_path>).

    With folder_id, the files of that folder only (its direct children). Every
    page is read: the listing stopped after 20 pages of 50, and the test
    account's chat project held 1,188 files, so the newest ones (the copies of
    a presentation asked for again and again) were missing. A new file then
    took a name already used, was refused eight times with path_conflict and
    the turn ended with no file (staging 2026-11-21).
    """
    paths: dict[str, dict[str, Any]] = {}
    cursor: str | None = None
    for _ in range(MAX_LISTING_PAGES):
        query = [f"limit={LISTING_PAGE}"]
        if folder_id:
            query.append("folder_id=" + folder_id)
        if cursor:
            query.append("cursor=" + cursor)
        status, page = await execution.broker.public(
            "GET", "files" + ("?" + "&".join(query) if query else "")
        )
        if status != 200:
            break
        for file in page.get("items", []):
            if file.get("folder_id") and file.get("relative_path"):
                key = str(
                    PurePosixPath(str(file["folder_id"])) / str(file["relative_path"])
                )
                paths[key] = dict(
                    file_id=file["id"],
                    relative_path=file["relative_path"],
                    sha256=file.get("sha256"),
                    version_id=file.get("version_id"),
                )
        cursor = page.get("next_cursor")
        if not cursor:
            break
    else:
        logging.getLogger(__name__).warning(
            "project_file_paths_truncated pages=%d files=%d",
            MAX_LISTING_PAGES,
            len(paths),
        )
    return paths


async def taken_names(execution: Any, folder_id: str) -> set[str]:
    """The names taken in one folder now (chat_file_names.publish_copy reads
    them again when a name it chose turns out to be taken)."""
    from services.orchestrator.chat_file_names import folder_names

    return folder_names(await project_file_paths(execution, folder_id), folder_id)


async def approve_unattended(execution: Any, approval: dict[str, Any]) -> bool:
    """Accept an overwrite approval on the person's behalf, behind the chat only.

    Owner decision of 2026-11-11: in the hidden chat workspace, where no
    approval card can be answered, overwriting a file is approved
    automatically. The earlier versions are kept, and a link already given
    keeps serving its own version. The decision goes through the same
    endpoint as a click, as the approver, and is audited like one.
    """
    from services.retrieval.project_identity import ProjectError

    try:
        digest = approval.get("action_digest")
        if not digest:
            status, session = await execution.broker.public(
                "GET", "work-sessions/" + execution.session["id"]
            )
            pending = session.get("pending_approvals", []) if status == 200 else []
            digest = next(
                (
                    a.get("action_digest")
                    for a in pending
                    if a.get("id") == approval["id"]
                ),
                None,
            )
        if not digest:
            return False
        status, _ = await execution.broker.public(
            "POST",
            "approvals/" + str(approval["id"]) + "/decision",
            body=json.dumps({"allow": True, "action_digest": digest}).encode(),
            headers={
                "Content-Type": "application/json",
                "Idempotency-Key": "chat-approve-" + str(approval["id"]),
            },
        )
    except ProjectError:
        return False
    return bool(status == 200)


def overwrite_effects(file: dict[str, Any], content: bytes) -> dict[str, Any]:
    """What an overwrite approval binds: the file as read now and the new bytes
    (the same fields as ProjectFiles.overwrite_effects on the retrieval side)."""
    return dict(
        file_id=str(file["id"]),
        folder_id=str(file["folder_id"]),
        path=str(file["relative_path"]),
        base_version=str(file["version_id"]),
        revision=int(file["revision"]),
        sha256=hashlib.sha256(content).hexdigest(),
        size_bytes=len(content),
    )


async def approved_overwrite(
    execution: Any,
    tools: Any,
    effect: dict[str, Any],
    deadline: float,
    *,
    own: bool = False,
    issued: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """An overwrite approval given on the person's behalf for these effects, or
    None and the reason. issued, when given, receives the approval as it was
    asked, allowed or not.

    own: the file was created in this turn, and this is Atlas's own next
    version of it (a retry after its self-check). Nobody had it before the
    turn: it is approved on the person's behalf, as behind the chat.
    Staging -159: the retry of a deck created in the same turn waited 120 s
    for a card nobody expected, then the answer explained that the
    regeneration had not been approved.

    Behind the chat (approvals_unattended) every one is given this way. In
    project mode the person answers, and the turn does not wait for it:
    waiting_changes.propose.

    The examination decides in the person's place what they would have refused:
    a version that breaks what the current one was proven to do is not given
    the approval (kept_work.BROKE), and the current one stands.
    """
    from services.orchestrator import examiner_turn, kept_work
    from services.orchestrator.code_tools import wait_for_approval
    from services.retrieval.project_identity import ProjectError

    governed = examiner_turn.governing.get()
    if (
        not own
        and governed is not None
        and governed.breaks(effect["sha256"])
        and not kept_work.told(tools, effect["sha256"])
    ):
        return None, kept_work.BROKE

    try:
        approval = await execution.broker.call(
            "approvals",
            dict(
                execution.fence(),
                action_kind="overwrite",
                effects=effect,
                maximum_bytes=int(effect["size_bytes"]),
                approver_member_id=execution.session["lease"]["holder_member_id"],
                destination=dict(kind="server", ref=execution.broker.project),
            ),
        )
    except ProjectError as error:
        detail = str(error.args[-1] if error.args else error)
        return None, "approval_failed: " + detail[:80]
    if issued is not None:
        issued.append(dict(approval))
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None, "expired"
    if (
        own or getattr(tools, "approvals_unattended", False)
    ) and not await approve_unattended(execution, approval):
        # Never hold a chat answer for an approval nobody can give.
        return None, "unattended"
    decision = await wait_for_approval(execution, tools, approval, min(120, remaining))
    # The broker records an accepted approval as "allowed".
    if decision != "allowed":
        return None, str(decision)
    return dict(approval), ""


async def deliverables_folder(execution: Any) -> str | None:
    status, project = await execution.broker.public("GET", "")
    if status != 200 or not project.get("deliverables_folder_id"):
        return None
    return str(project["deliverables_folder_id"])


def root_folder(folders: list[dict[str, Any]]) -> str | None:
    """The project's top folder: where files written outside any folder go."""
    for folder in folders:
        if not folder.get("parent_id"):
            return str(folder["id"])
    return str(folders[0]["id"]) if folders else None


def place(
    path: str, folder_ids: set[str], default: str | None
) -> tuple[str, str] | None:
    """(folder_id, relative path) of a workspace path.

    Base files are imported under their folder id; an engine or a command may
    also write at the workspace root (for example /workspace/stats.py). Those
    files belong to the project's top folder.
    """
    parts = path.split("/", 1)
    if len(parts) == 2 and parts[0] in folder_ids:
        return parts[0], parts[1]
    if default is None:
        return None
    return default, path


def turn_saved_names(tools: Any) -> set[str]:
    """The files this turn has already saved in the chat project, by saved name."""
    names: set[str] = set()
    turn_files = getattr(tools, "turn_files", None)
    if isinstance(turn_files, dict):
        names.update(str(name) for name in turn_files.values())
    for receipt in getattr(tools, "deliverables", ()):
        if isinstance(receipt, dict) and receipt.get("relative_path"):
            names.add(str(receipt["relative_path"]))
    return names


def chat_target(
    relative: str,
    content: bytes | None,
    folder_id: str,
    existing: dict[str, dict[str, Any]],
    answers: list[str],
    project: str,
    turn_names: Iterable[str] = (),
) -> str | None:
    """In the hidden chat project, the existing file a workspace file stands for.

    The name or one of its numbered copies holding the same bytes (linked as it
    is), else the one this conversation's answers linked last, or this turn
    already saved (updated in place, the overwrite being approved
    automatically there). None when the name is free or taken only by other
    conversations: the file is then saved under its name or as a numbered copy.

    A file saved earlier in this turn is this conversation's own although no
    answer links it yet: written again, it is that file's next version, never
    a "(2)" copy beside it (a person who asked for a name read its copy back).
    """
    from services.orchestrator.chat_file_names import (
        family,
        folder_names,
        last_delivered,
    )

    names = family(relative, folder_names(existing, folder_id))
    if not names:
        return None
    if content is not None:
        digest = hashlib.sha256(content).hexdigest()
        for name in names:
            if existing[folder_id + "/" + name].get("sha256") == digest:
                return name
    own = set(turn_names)
    saved_now = [name for name in names if name in own]
    return saved_now[-1] if saved_now else last_delivered(names, answers, project)


def existing_target(
    execution: Any,
    tools: Any,
    relative: str,
    content: bytes | None,
    folder_id: str,
    existing: dict[str, dict[str, Any]],
) -> str | None:
    """The project file (its key in existing) a new workspace file stands for,
    or None: the file is new. In the hidden chat project, see chat_target."""
    if not getattr(tools, "numbered_copies", False):
        key = folder_id + "/" + relative
        return key if key in existing else None
    target = chat_target(
        relative,
        content,
        folder_id,
        existing,
        getattr(tools, "earlier_answers", []),
        execution.broker.project,
        turn_saved_names(tools),
    )
    return None if target is None else folder_id + "/" + target


async def stands_for_project_file(
    execution: Any, tools: Any, path: str, content: bytes
) -> bool:
    """Whether a workspace file is a copy of a project file: written again, it
    is that file's next version, not a new file."""
    existing = await project_file_paths(execution)
    if path in existing:
        return True
    status, folders = await execution.broker.public("GET", "folders")
    items = list(folders.get("items", [])) if status == 200 else []
    default = await deliverables_folder(execution) or root_folder(items)
    placed = place(path, {str(folder["id"]) for folder in items}, default)
    if placed is None:
        return False
    return (
        existing_target(
            execution, tools, placed[1], content, default or placed[0], existing
        )
        is not None
    )


async def save_new_files(
    execution: Any, workspace: Any, tools: Any, base: Any
) -> dict[str, Any]:
    """Publish the turn's new workspace files as project files, strategy created."""
    report, _ = await _export_and_save_new_files(execution, workspace, tools, base)
    return report


async def _export_and_save_new_files(
    execution: Any,
    workspace: Any,
    tools: Any,
    base: Any,
    state: str = "done",
    dry: bool = False,
) -> tuple[dict[str, Any], dict[str, bytes]]:
    """dry: only read what the turn changed (report["modified"]), what its
    end would save (report["would_save"]) and the exported bytes; nothing is
    published. A file the store refuses is in report["refused"] with its
    reason (refused_files), dry or not: the same check decides both."""
    from services.orchestrator import use_evidence
    from services.orchestrator.terminal_client import ProjectPublisher, VerifiedDocument
    from services.retrieval.project_identity import ProjectError

    report: dict[str, Any] = {
        "saved": [],
        "skipped": [],
        "not_saved": [],
        "modified": [],
        "refused": [],
    }
    baseline = str(workspace.metadata().get("baseline", ""))
    if not baseline:
        return report, {}
    exported = await workspace.invoke(
        "export",
        # A repository's own metadata tells a clone (nested_repository_files).
        {"baseline": baseline, "without": INSTALLED},
        60,
    )
    if exported.get("error"):
        report["error"] = str(exported["error"])
        return report, {}
    bases = base_workspace_paths(base)
    new_paths, modified, binary = changed(exported)
    contents = archive_files(base64.b64decode(exported["archive"], validate=True))
    new_paths = nested_repository_files(new_paths, contents)
    start = workspace_copies.start_state(workspace)
    if start is None:
        # Told apart by the versions of each file instead (modified_targets).
        report["start_unknown"] = True

    def not_changed(path: str, project_sha256: Any = None) -> str:
        """Why this copy of a project file is not a change of this turn, or ""."""
        content = contents.get(path)
        if kept_work.waits(tools, path, content):
            return "kept_from_an_earlier_turn"
        if content is None or project_sha256 == workspace_copies.digest(content):
            return ""
        if workspace_copies.untouched(start, path, content):
            return "not_changed_by_turn"
        if workspace_copies.unfollowed(tools, path):
            return "published_version_stands"
        return ""

    def refuse(refused: refused_files.Refused) -> None:
        report["refused"].append(refused)
        if not dry:
            from services.orchestrator import examiner_turn

            # The examiner, when one runs on this turn, reads it as written
            # and not delivered.
            examiner_turn.refused(refused.name, refused.content, refused.reason())

    # A project file Atlas wrote over for a publication is that publication's,
    # and the area the harness owns holds no project file (use_evidence.py).
    for path in modified:
        if use_evidence.harness_file(path) or (
            path in contents and use_evidence.placed_copy(tools, path, contents[path])
        ):
            continue
        reason = (
            "published"
            if published_here(tools, path, contents.get(path))
            else not_changed(path)
        )
        if reason:
            report["skipped"].append({"path": path, "reason": reason})
        else:
            report["modified"].append(path)
    status, folders = await execution.broker.public("GET", "folders")
    if status != 200:
        report["error"] = "folders_unavailable"
        return report, {}
    folders_by_id = {str(f["id"]): f for f in folders["items"]}
    source_version_ids = [
        str(v["version_id"]) for v in execution.session["base_file_versions"]
    ]
    publisher = ProjectPublisher(execution)
    existing = await project_file_paths(execution)
    # Work publications always land in the project's deliverables folder (the
    # retrieval side refuses any other); files written at the workspace root go
    # there too, so a later turn finds them at the same project path.
    default = await deliverables_folder(execution) or root_folder(
        list(folders["items"])
    )
    copies_delivered = only_picture_copies(tools, new_paths, report["modified"])
    kept_by_tools = tool_directories(contents)
    for path in new_paths:
        if any(ord(mark) < 32 or "\ud800" <= mark <= "\udfff" for mark in path):
            # Written in an older encoding, or with a line break: no project file
            # can be named so.
            shown = path.encode("utf-8", "replace").decode()
            report["skipped"].append({"path": shown, "reason": "name"})
            continue
        if use_evidence.harness_file(path):
            # What the instruments wrote while the agent used a file (pages
            # drawn, for example): the harness's, never a project file.
            report["skipped"].append({"path": path, "reason": "harness_area"})
            continue
        if not kept_by_tools.isdisjoint(map(str, PurePosixPath(path).parents)):
            report["skipped"].append({"path": path, "reason": "cache"})
            continue
        placed = place(path, set(folders_by_id), default)
        if placed is None:
            report["skipped"].append({"path": path, "reason": "unknown_folder"})
            continue
        relative = placed[1]
        folder_id = default or placed[0]
        if path in bases:
            continue
        if path in contents and use_evidence.placed_copy(tools, path, contents[path]):
            # Atlas wrote it for the agent to use before publication: its
            # publication delivered it, or refused it (use_evidence.py).
            report["skipped"].append({"path": path, "reason": "publication_copy"})
            continue
        if published_here(tools, path, contents.get(path)):
            # Published by this turn as it is: delivered once, not twice.
            report["skipped"].append({"path": path, "reason": "published"})
            continue
        if picture_copy(tools, path) and not copies_delivered:
            # The harness's copy of a picture the turn drew, for a command to
            # compose: what the turn built or published is the result.
            report["skipped"].append({"path": path, "reason": "picture_copy"})
            continue
        numbered = bool(getattr(tools, "numbered_copies", False))
        target = existing_target(
            execution, tools, relative, contents.get(path), folder_id, existing
        )
        if target is not None:
            # Created by an earlier turn of this session (kept workspace), so
            # already a project file: saving it is an overwrite, with approval,
            # when this turn changed it. A copy left as it was found says
            # nothing of the project's file, which may have changed since.
            # Behind the chat, the same bytes are already there, or this
            # conversation saved the file: linked as it is, or updated
            # (auto-approved overwrite).
            reason = not_changed(path, existing[target].get("sha256"))
            if reason:
                report["skipped"].append({"path": path, "reason": reason})
                continue
            report["modified"].append(path)
            if numbered:
                report.setdefault("targets", {})[path] = target
            continue
        content = contents.get(path)
        if content is None:
            report["skipped"].append({"path": path, "reason": "missing"})
            continue
        if kept_work.waits(tools, path, content):
            report["skipped"].append({"path": path, "reason": not_changed(path)})
            continue
        found = await asyncio.to_thread(refused_files.verdict, path, relative, content)
        if found.skip is not None:
            report["skipped"].append({"path": path, "reason": found.skip})
            if found.refused is not None:
                refuse(found.refused)
            continue
        kept = len(report["saved"]) + len(report.get("would_save", []))
        if kept >= MAX_SAVED_FILES:
            report["not_saved"].append(path)
            continue
        if dry:
            report.setdefault("would_save", []).append({"path": path, "name": relative})
            continue
        document = VerifiedDocument(
            content=content,
            preview=found.preview,
            sha256=hashlib.sha256(content).hexdigest(),
        )
        # Each publication moves the folder revision: read it fresh every time.
        status, listing = await execution.broker.public("GET", "folders")
        folder = (
            next(
                (f for f in listing.get("items", []) if str(f["id"]) == folder_id), None
            )
            if status == 200
            else None
        )
        if folder is None:
            report["skipped"].append({"path": path, "reason": "folder_unavailable"})
            continue
        try:
            if numbered:
                # A name another conversation took is saved as a numbered copy;
                # a folder moved by a publication meanwhile is retried.
                from services.orchestrator.chat_file_names import (
                    folder_names,
                    folder_revision,
                    publish_copy,
                )

                receipt, relative = await publish_copy(
                    lambda name, revision: publisher.publish(
                        document,
                        name,
                        "created",
                        source_version_ids,
                        revision,
                        str(uuid4()),
                        60,
                    ),
                    relative,
                    folder_names(existing, folder_id),
                    lambda: folder_revision(execution, folder_id),
                    lambda: taken_names(execution, folder_id),
                )
                existing[folder_id + "/" + relative] = dict(
                    file_id=receipt.get("id"), relative_path=relative
                )
            else:
                receipt = await publisher.publish(
                    document,
                    relative,
                    "created",
                    source_version_ids,
                    folder["revision"],
                    str(uuid4()),
                    60,
                )
        except ProjectError as error:
            # One refused file never fails the turn: it is reported, not saved.
            refusal = refused_files.at_save(path, relative, content, error)
            report["skipped"].append(
                {"path": path, "reason": "refused: " + refusal.code}
            )
            refuse(refusal)
            continue
        # The receipt carries no path; the answer link names the saved file.
        receipt = dict(receipt, relative_path=relative)
        tools.deliverables.append(receipt)
        report.setdefault("receipts", []).append(receipt)
        report["saved"].append(
            {
                "path": relative,
                "folder_id": folder_id,
                "file_version_id": receipt["file_version_id"],
            }
        )
    return report, contents


async def modified_targets(
    execution: Any, report: dict[str, Any], contents: dict[str, bytes]
) -> list[tuple[str, dict[str, Any] | None, bytes | None]]:
    """Each modified workspace path of a report with the project file it
    stands for (None: no such file) and the bytes the turn wants to write.

    When what the turn started with is not known (start_unknown), a file whose
    bytes are an earlier version of its project file is an old copy, never a
    change; one whose versions cannot be read is reported not saved."""
    if not report.get("modified"):
        return []
    # Session base versions carry ids only, and files saved by earlier turns of
    # the session are not in its base: resolve paths against the project files.
    bases = await project_file_paths(execution)
    status, folders = await execution.broker.public("GET", "folders")
    items = list(folders.get("items", [])) if status == 200 else []
    folder_ids = {str(f["id"]) for f in items}
    default = await deliverables_folder(execution) or root_folder(items)
    targets = report.get("targets") or {}
    found: list[tuple[str, dict[str, Any] | None, bytes | None]] = []
    for path in report.get("modified") or []:
        placed = place(path, folder_ids, default)
        key = targets.get(path) or (placed[0] + "/" + placed[1] if placed else None)
        entry, content = bases.get(key) if key else None, contents.get(path)
        if (
            report.get("start_unknown")
            and entry is not None
            and content is not None
            and entry.get("sha256") != workspace_copies.digest(content)
        ):
            held = await workspace_copies.held_digests(execution, str(entry["file_id"]))
            if held is None:
                report["not_saved"].append(
                    {"path": path, "reason": "versions_unavailable"}
                )
                continue
            if workspace_copies.digest(content) in held:
                report["skipped"].append({"path": path, "reason": "earlier_version"})
                continue
        found.append((path, entry, content))
    return found


def approval_pending(approval: dict[str, Any] | None, reason: str) -> bool:
    """Whether an approval nobody answered during the wait can still be
    answered: the store keeps it (waiting_changes.py), or it was asked and its
    own expiry has not passed."""
    if approval is not None and reason == waiting_changes.WAITING:
        return True
    if approval is None or reason != "expired":
        return False
    from datetime import datetime, timezone

    try:
        expires = datetime.fromisoformat(str(approval.get("expires_at") or ""))
    except ValueError:
        return False
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return expires > datetime.now(timezone.utc)


def note_change(
    report: dict[str, Any],
    entry: dict[str, Any],
    content: bytes,
    reason: str,
    approval: dict[str, Any] | None = None,
    path: str = "",
) -> None:
    """Record what became of a project file the turn changed: applied (no
    reason), or not applied and why. The bytes the turn wants to write go to
    the examiner when one runs on this turn (examiner_turn.changed), and are
    kept for the next one when they are not applied (kept_work.py); path is
    where the workspace holds them."""
    from services.orchestrator import examiner_turn

    code = reason.split(":", 1)[0].strip()
    state = (
        "applied"
        if not reason
        else "awaiting_approval"
        if approval_pending(approval, code)
        else "not_applied"
    )
    name = str(entry.get("relative_path") or "")
    identifier = str((approval or {}).get("id") or "")
    report.setdefault("changes", []).append(
        {
            "path": name,
            "file_id": str(entry.get("file_id") or ""),
            "state": state,
            "reason": code,
            "approval_id": identifier,
            "workspace_path": path,
            "base": str(entry.get("sha256") or ""),
            "content": content,
        }
    )
    examiner_turn.changed(name, content, state, code, identifier)


class TurnFiles(NamedTuple):
    """What a turn's workspace holds for the person: the project files it
    changed and the new files its end would save, each as (workspace path,
    project path, bytes), and the new files the project would refuse."""

    changed: list[tuple[str, str, bytes]]
    new: list[tuple[str, str, bytes]]
    refused: list[refused_files.Refused]


async def turn_files(
    execution: Any, workspace: Any, tools: Any, base: Any
) -> TurnFiles:
    """What the turn's workspace holds for the person so far, read only
    (nothing is saved and no approval is asked). A file whose bytes the
    project already holds is not a change; the new files are the ones the
    save itself would keep, and the refused ones those it would not."""
    if not enabled():
        return TurnFiles([], [], [])
    report, contents = await _export_and_save_new_files(
        execution, workspace, tools, base, dry=True
    )
    if not contents:
        return TurnFiles([], [], [])
    changed = [
        (path, str(entry.get("relative_path") or ""), content)
        for path, entry, content in await modified_targets(execution, report, contents)
        if entry is not None
        and content is not None
        and entry.get("relative_path")
        and entry.get("sha256") != hashlib.sha256(content).hexdigest()
    ]
    new = [
        (str(item["path"]), str(item["name"]), contents[str(item["path"])])
        for item in report.get("would_save", [])
        if str(item["path"]) in contents
    ]
    return TurnFiles(changed, new, list(report["refused"]))


async def workspace_files(
    execution: Any, workspace: Any, tools: Any, base: Any
) -> tuple[list[tuple[str, str, bytes]], list[tuple[str, str, bytes]]]:
    """The changed project files and the new files of turn_files."""
    found = await turn_files(execution, workspace, tools, base)
    return found.changed, found.new


async def changed_files(
    execution: Any, workspace: Any, tools: Any, base: Any
) -> list[tuple[str, str, bytes]]:
    """The project files the turn has changed in its workspace so far
    (workspace_files)."""
    return (await workspace_files(execution, workspace, tools, base))[0]


def opens(name: str, content: bytes) -> bool:
    """Whether a file opens in the format its name says, as far as code can
    tell: an office file or a picture is read, a text is decoded, and a format
    with a parser at hand is parsed. A format without one always opens."""
    suffix = PurePosixPath(name).suffix.lower()
    if suffix in IMAGE_MIMES:
        return valid_image(name, content)
    if not allowed_type(name):
        return skip_reason(name, content) != "type"
    try:
        text = content.decode("utf-8")
        if suffix == ".py":
            ast.parse(text)
        elif suffix == ".json":
            json.loads(text)
        elif suffix == ".toml":
            tomllib.loads(text)
    except (ValueError, SyntaxError, RecursionError, MemoryError):
        return False
    return True


async def left_unreadable(
    execution: Any, entry: dict[str, Any], name: str, content: bytes
) -> bool:
    """Whether a turn stopped in the middle left this project file in a state
    that does not open, while the version it started from does. A file that did
    not open before is not the turn's doing; one whose earlier version cannot
    be read now is not proposed as it is."""
    from services.retrieval.project_identity import ProjectError

    if await asyncio.to_thread(opens, name, content):
        return False
    try:
        earlier = await execution.broker.content(
            str(entry["file_id"]),
            str(entry["version_id"]),
            execution.session["effective_limits"]["expanded_bytes"],
        )
    except (ProjectError, OSError, ValueError):
        return True
    return await asyncio.to_thread(opens, name, bytes(earlier))


async def save_modified_files(
    execution: Any,
    tools: Any,
    report: dict[str, Any],
    contents: dict[str, bytes],
    *,
    seconds: float = APPROVALS_SECONDS,
    stopped: bool = False,
) -> None:
    """Save modified base files as new versions, each behind an overwrite approval.

    Project mode 4.5: overwriting existing content requires the owner's
    approval. Each modified file is proposed to the person, and written when
    they accept, by the store (waiting_changes.py). Behind the chat the
    approval is given here and the version posted. Never fails the turn: every
    outcome is recorded in the report. seconds is what the turn has left for
    it. stopped: a file the turn left in the middle of a change
    (left_unreadable) is not proposed.
    """
    from services.retrieval.project_identity import ProjectError

    if not report.get("modified"):
        return
    deadline = time.monotonic() + min(APPROVALS_SECONDS, seconds)
    unattended = getattr(tools, "approvals_unattended", False) is True
    for path, entry, content in await modified_targets(execution, report, contents):
        if entry is None:
            report.setdefault("not_saved", []).append(
                {"path": path, "reason": "no_base_file"}
            )
            continue
        if content is None:
            report.setdefault("not_saved", []).append(
                {"path": path, "reason": "missing"}
            )
            continue
        if entry.get("sha256") == hashlib.sha256(content).hexdigest():
            # The project already holds these exact bytes: nothing to overwrite,
            # nothing to approve, but the answer still links the file. The chat's
            # project is shared by its conversations, and a CSV written again
            # with the same name and content came back with no link at all
            # (staging corpus 2026-11-11).
            if entry.get("version_id"):
                report.setdefault("unchanged", []).append(
                    {
                        "path": str(entry.get("relative_path")),
                        "file_id": str(entry["file_id"]),
                        "file_version_id": str(entry["version_id"]),
                    }
                )
            continue
        if skip_reason(str(entry.get("relative_path")), content) == "type":
            report.setdefault("not_saved", []).append({"path": path, "reason": "type"})
            note_change(report, entry, content, "type", path=path)
            continue
        cause = ""
        if stopped and await left_unreadable(
            execution, entry, str(entry.get("relative_path")), content
        ):
            cause = kept_work.UNREADABLE
        elif (
            not unattended
            and deadline - time.monotonic() < waiting_changes.PROPOSE_SECONDS
        ):
            cause = kept_work.TURN_TIME
        if cause:
            report.setdefault("not_saved", []).append({"path": path, "reason": cause})
            note_change(report, entry, content, cause, path=path)
            continue
        status, file = await execution.broker.public(
            "GET", "files/" + str(entry["file_id"])
        )
        if status != 200:
            report.setdefault("not_saved", []).append(
                {"path": path, "reason": "file_unavailable"}
            )
            note_change(report, entry, content, "file_unavailable", path=path)
            continue
        effect = overwrite_effects(file, content)
        if not unattended:
            waiting, reason = await waiting_changes.propose(tools, effect, content)
            reason = reason or waiting_changes.WAITING
            report.setdefault("not_saved", []).append({"path": path, "reason": reason})
            note_change(
                report,
                entry,
                content,
                reason,
                waiting.approval if waiting is not None else None,
                path,
            )
            continue
        issued: list[dict[str, Any]] = []
        approval, reason = await approved_overwrite(
            execution, tools, effect, deadline, issued=issued
        )
        if approval is None:
            report.setdefault("not_saved", []).append({"path": path, "reason": reason})
            note_change(
                report, entry, content, reason, issued[0] if issued else None, path
            )
            continue
        boundary = "atlas-" + uuid4().hex
        body = b"".join(
            [
                b"--" + boundary.encode() + b"\r\n",
                b'Content-Disposition: form-data; name="base_version"\r\n\r\n',
                str(effect["base_version"]).encode() + b"\r\n",
                b"--" + boundary.encode() + b"\r\n",
                b'Content-Disposition: form-data; name="approval_id"\r\n\r\n',
                str(approval["id"]).encode() + b"\r\n",
                b"--" + boundary.encode() + b"\r\n",
                (
                    b'Content-Disposition: form-data; name="file"; filename="'
                    + PurePosixPath(path).name.encode()
                    + b'"\r\nContent-Type: application/octet-stream\r\n\r\n'
                ),
                content + b"\r\n",
                b"--" + boundary.encode() + b"--\r\n",
            ]
        )
        try:
            status, version = await execution.broker.public(
                "POST",
                "files/" + str(file["id"]) + "/versions",
                body=body,
                headers={
                    "Content-Type": "multipart/form-data; boundary=" + boundary,
                    "If-Match": '"' + str(file["revision"]) + '"',
                    # Every write through the project API needs one; the approval
                    # id makes a retry of the same overwrite idempotent.
                    "Idempotency-Key": "work-save-" + str(approval["id"]),
                },
            )
        except ProjectError as error:
            report.setdefault("not_saved", []).append(
                {
                    "path": path,
                    "reason": "post_failed: "
                    + str(error.args[-1] if error.args else error)[:80],
                }
            )
            note_change(report, entry, content, "post_failed", path=path)
            continue
        if status != 201:
            report.setdefault("not_saved", []).append(
                {
                    "path": path,
                    "reason": "post_failed: "
                    + str(version.get("error", "unknown"))[:80],
                }
            )
            note_change(report, entry, content, "post_failed", path=path)
            continue
        note_change(report, entry, content, "", path=path)
        # The store made a deliverable of what the turn saved
        # (ProjectFiles.deliver_saved): the answer links it like a publication.
        delivered = version.get("deliverable")
        if isinstance(delivered, dict):
            report.setdefault("receipts", []).append(delivered)
        report.setdefault("saved_modified", []).append(
            {
                "path": str(file["relative_path"]),
                "folder_id": str(file["folder_id"]),
                "file_id": str(file["id"]),
                "file_version_id": version["id"],
                "delivered": isinstance(delivered, dict),
            }
        )


async def save_turn_files(
    execution: Any,
    workspace: Any,
    tools: Any,
    base: Any,
    state: str,
    seconds: float = APPROVALS_SECONDS,
) -> dict[str, Any]:
    """Save what the turn made when the setting is on: every new file, and the
    project files it changed, each behind the person's approval. A turn one of
    its limits stopped saves the same way (save_stopped_turn_files). seconds is
    what the turn has left to wait for the approvals. What was not applied is
    kept for the next turn."""
    empty: dict[str, Any] = {
        "saved": [],
        "skipped": [],
        "not_saved": [],
        "modified": [],
    }
    if not enabled():
        return empty
    if state != "done":
        return await save_stopped_turn_files(
            execution, workspace, tools, base, state, seconds
        )
    report, contents = await _export_and_save_new_files(
        execution, workspace, tools, base
    )
    if report.get("modified") and contents:
        await save_modified_files(execution, tools, report, contents, seconds=seconds)
    await waiting_changes.look(tools, report, seconds)
    await kept_work.record(execution, workspace, tools, report, contents)
    log_report(report)
    return report


async def save_stopped_turn_files(
    execution: Any,
    workspace: Any,
    tools: Any,
    base: Any,
    state: str,
    seconds: float = APPROVALS_SECONDS,
) -> dict[str, Any]:
    """A turn that stopped before its end saves what it did, like a finished
    one: production 405 threw away a correction made and tested because the
    cost limit fell after it. The person gets what exists, with the turn's
    status said as it is. A file left in the middle of a change is not
    proposed. Never raises."""
    empty: dict[str, Any] = {
        "saved": [],
        "skipped": [],
        "not_saved": [],
        "modified": [],
    }
    try:
        report, contents = await _export_and_save_new_files(
            execution, workspace, tools, base, state
        )
    except Exception as error:  # noqa: BLE001 - the stopped turn says its status
        logging.getLogger(__name__).warning(
            "work_save stopped_turn error=%s", type(error).__name__
        )
        return empty
    try:
        if report.get("modified") and contents:
            await save_modified_files(
                execution, tools, report, contents, seconds=seconds, stopped=True
            )
        await waiting_changes.look(tools, report, seconds)
    except Exception as error:  # noqa: BLE001 - the new files are saved all the same
        logging.getLogger(__name__).warning(
            "work_save stopped_turn_changes error=%s", type(error).__name__
        )
        try:
            await note_unasked(execution, report, contents, kept_work.TURN_FAILED)
        except Exception as unread:  # noqa: BLE001 - said in the log
            logging.getLogger(__name__).warning(
                "work_save stopped_turn_changes_unread error=%s",
                type(unread).__name__,
            )
    await kept_work.record(execution, workspace, tools, report, contents)
    report["turn_state"] = state
    log_report(report)
    return report


async def note_unasked(
    execution: Any, report: dict[str, Any], contents: dict[str, bytes], reason: str
) -> None:
    """Record as not applied, for this reason, each changed project file of the
    report that nothing was recorded of."""
    noted = {change["workspace_path"] for change in report.get("changes", [])}
    for path, entry, content in await modified_targets(execution, report, contents):
        if (
            path not in noted
            and entry is not None
            and content is not None
            and entry.get("sha256") != hashlib.sha256(content).hexdigest()
        ):
            note_change(report, entry, content, reason, path=path)


async def unsaved(
    execution: Any, workspace: Any, tools: Any, base: Any, reason: str
) -> tuple[dict[str, Any], dict[str, bytes]]:
    """What a turn changed and made that nobody was asked about, read only: a
    report whose changes are not applied for this reason."""
    report, contents = await _export_and_save_new_files(
        execution, workspace, tools, base, dry=True
    )
    await note_unasked(execution, report, contents, reason)
    for item in report.get("would_save", []):
        path = str(item["path"])
        if path in contents:
            entry = {"relative_path": str(item["name"])}
            note_change(report, entry, contents[path], reason, path=path)
    return report, contents


def log_report(report: dict[str, Any]) -> None:
    """Paths only (never content): a silent skip must be visible in the log."""
    if report.get("error"):
        logging.getLogger(__name__).warning(
            "work_save not_read error=%s", str(report["error"])[:200]
        )
    logging.getLogger(__name__).warning(
        "work_save saved=%d modified_saved=%d skipped=%s not_saved=%s",
        len(report.get("saved", [])),
        len(report.get("saved_modified", [])),
        [(e.get("path", "")[-80:], e.get("reason")) for e in report.get("skipped", [])][
            :20
        ],
        [
            (e.get("path", "")[-80:], e.get("reason"))
            for e in report.get("not_saved", [])
            if isinstance(e, dict)
        ][:20],
    )


SAVED = {
    "fr": "Fichier du projet mis à jour : ",
    "de": "Projektdatei aktualisiert: ",
    "es": "Archivo del proyecto actualizado: ",
    "it": "File del progetto aggiornato: ",
}
# A file the project holds, given as it is (exact_files.py).
GIVEN = {
    "fr": "Fichier du projet : ",
    "de": "Projektdatei: ",
    "es": "Archivo del proyecto: ",
    "it": "File del progetto: ",
}
UNCHANGED = {
    "fr": "Fichier du projet (déjà à jour) : ",
    "de": "Projektdatei (bereits aktuell): ",
    "es": "Archivo del proyecto (ya actualizado): ",
    "it": "File del progetto (già aggiornato): ",
}


def project_file_lines(
    report: dict[str, Any], org: str, project: str, lang: str
) -> str:
    """Links to the project files a turn changed, wrote again unchanged, or
    gave as they are. One the store made a deliverable of (delivered) has its
    own links and card."""
    text = ""
    for key, labels, default in (
        ("saved_modified", SAVED, "Project file updated: "),
        ("unchanged", UNCHANGED, "Project file (already up to date): "),
        ("given", GIVEN, "Project file: "),
    ):
        for entry in report.get(key, []):
            if entry.get("delivered"):
                continue
            text += (
                "\n\n"
                + labels.get(lang, default)
                + f"[{entry['path']}](/api/atlas/orgs/{org}/projects/{project}"
                + f"/files/{entry['file_id']}/content?version={entry['file_version_id']})"
            )
    return text
