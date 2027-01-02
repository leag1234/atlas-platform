"""Files the project holds, given as they are: alone, or together in one archive.

"Give me a ZIP of the four current files" had no tool: each file was written
again through the model, and one copy came out altered. publish_document takes
files, the project paths of what is asked. The bytes are read from the store,
their digest compared, and never pass through the model:

- with a path ending in .zip, code puts them together, each under its relative
  path (packages/file_archive.py), and the archive is published like any file,
  within the same limits;
- with another path, each file is linked as it is: nothing is published, the
  link gives its current version.

An archive a command built in the workspace is published by its path, without
files: this is how files the turn itself changed are put together.

Which files may be named: those of this project in folders Work may read; in
the project behind the chat, which all of a person's conversations share, only
those of this conversation. The store checks each reading again.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from pathlib import PurePosixPath
import time
from typing import Any

from packages import file_archive
from services.orchestrator import file_versions, use_evidence

log = logging.getLogger(__name__)
ARCHIVE = ".zip"
MAX_FILES = 200
NAMES_SAID = 40

FILES: dict[str, Any] = {
    "type": "array",
    "items": {"type": "string"},
    "description": "Files the project already holds, by their project path, given to "
    "the person byte for byte as they are now. With a path ending in .zip they are "
    "put together in one archive, their relative paths kept; with any other path each "
    "one is linked. No content, title or slides.",
}
USE = (
    " To give the person files the project already holds as they are (one again, or "
    "several in one ZIP), send files with their project paths and no content; never "
    "write a file's content again to give it back. A file this turn wrote is given the "
    "same way, by its path in the workspace."
)
UNKNOWN = (
    "unknown_project_file: {name} names no file of the project this turn can give, and "
    "no file of the workspace. The files of the project are: {names}."
)
SEVERAL = "ambiguous_project_file: {name} names several files: {names}. Give one path."
GIVEN = (
    "Nothing was published: the project already holds this exactly as it is. The answer "
    "is given the link to its current version by the application; do not write it again. "
    "When nothing else is asked, the work is done: write the answer, and say that "
    "nothing had to change."
)
FROM_WORKSPACE = (
    "The archive holds each file byte for byte under its path; these come from the "
    "workspace, as they are now: {names}."
)
ARCHIVED = (
    "The archive holds the project's current version of each file, byte for byte, under "
    "its relative path. A change of this turn that is not saved yet is not in it."
)
TOO_LARGE = (
    "archive_size_limit: these files are too large for one archive. Name fewer of them."
)


def asked(value: Any) -> list[str]:
    """The files a call names; some providers send a list as its JSON text."""
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except ValueError:
            decoded = value
        value = decoded if isinstance(decoded, list) else [value]
    names = [str(item) for item in value] if isinstance(value, list) else []
    if not names or len(names) > MAX_FILES or not all(names):
        raise ValueError(f"files names 1 to {MAX_FILES} files by their project path")
    return list(dict.fromkeys(names))


def _here(tools: Any) -> set[str]:
    """The files and versions of this conversation (their identifiers)."""
    listed = file_versions.of(tools)
    return {
        *(
            version.file_id
            for file in (listed.files if listed is not None else [])
            for version in file.versions
        ),
        *(str(b["file_id"]) for b in tools.execution.session["base_file_versions"]),
        *(str(receipt.get("file_version_id")) for receipt in tools.deliverables),
    }


async def _available(tools: Any) -> dict[str, dict[str, Any]]:
    """The files this turn may give, by <folder id>/<relative path>, with the
    name of the folder each one is in."""
    from services.orchestrator.work_save import project_file_paths
    from services.retrieval.project_identity import ProjectError

    status, listing = await tools.execution.broker.public("GET", "folders")
    if status != 200:
        raise ProjectError(status, "dependency_unavailable")
    folders = {str(folder["id"]): folder for folder in listing.get("items", [])}

    def readable(identifier: str | None) -> bool:
        seen: set[str] = set()
        while identifier is not None:
            folder = folders.get(str(identifier))
            if folder is None or str(identifier) in seen:
                return False
            if folder.get("locality") != "server" or folder.get("model_use") != "allow":
                return False
            seen.add(str(identifier))
            identifier = folder.get("parent_id")
        return True

    here = _here(tools) if getattr(tools, "numbered_copies", False) is True else None
    found: dict[str, dict[str, Any]] = {}
    for key, entry in (await project_file_paths(tools.execution)).items():
        folder = key[: -len(str(entry["relative_path"])) - 1]
        if not readable(folder) or (
            here is not None
            and not {str(entry["file_id"]), str(entry["version_id"])} & here
        ):
            continue
        found[key] = dict(entry, folder=str(folders[folder].get("name") or folder))
    return found


def _names(key: str, file: dict[str, Any]) -> list[list[str]]:
    """What names a file, the most exact first: its identifier, its path with
    its folder, its relative path, then its file name."""
    path = str(file["relative_path"])
    return [
        [str(file["file_id"])],
        [key, f"{file['folder']}/{path}"],
        [path],
        [PurePosixPath(path).name],
    ]


def _one(name: str, files: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """The file a name says, by the most exact name that is one's."""
    wanted = {name, use_evidence.relative(name) or name}
    for rank in range(4):
        found = [
            file for key, file in files.items() if wanted & set(_names(key, file)[rank])
        ]
        if len(found) == 1:
            return found[0]
        if found:
            names = [f"{file['folder']}/{file['relative_path']}" for file in found]
            raise ValueError(
                SEVERAL.format(
                    name=json.dumps(name), names=json.dumps(names[:NAMES_SAID])
                )
            )
    names = sorted(str(file["relative_path"]) for file in files.values())
    raise ValueError(
        UNKNOWN.format(
            name=json.dumps(name[:200]), names=json.dumps(names[:NAMES_SAID])
        )
    )


async def give(
    tools: Any,
    files: list[dict[str, Any]],
    deadline: float,
    content: bytes | None = None,
) -> dict[str, Any]:
    """Link files as they are: the answer names each once (file_states.lines),
    and who examines the turn reads them like what it delivers. content: the
    bytes of the one file, when the turn has just written them again."""
    from services.orchestrator import examiner_turn
    from services.retrieval.project_identity import ProjectError

    given = getattr(tools, "given_files", None)
    if not isinstance(given, list):
        given = tools.given_files = []
    for file in files:
        entry = dict(
            path=str(file["relative_path"]),
            file_id=str(file["file_id"]),
            file_version_id=str(file["version_id"]),
        )
        if entry in given:
            continue
        given.append(entry)
        if examiner_turn.current.get() is not None:
            try:
                raw = content or await _bytes(tools, file, deadline)
            except (ProjectError, TimeoutError, OSError) as error:
                log.warning("given_file_unread error=%s", type(error).__name__)
            else:
                examiner_turn.held(entry["path"], raw)
    return dict(
        given=[str(file["relative_path"]) for file in files],
        note=GIVEN,
    )


async def _bytes(tools: Any, file: dict[str, Any], deadline: float) -> bytes:
    """The stored bytes of the current version, compared with their digest."""
    from services.retrieval.project_identity import ProjectError

    if "raw" in file:
        return bytes(file["raw"])
    async with asyncio.timeout(max(1.0, deadline - time.monotonic())):
        raw = bytes(
            await tools.execution.broker.content(
                str(file["file_id"]),
                str(file["version_id"]),
                file_archive.EXPANDED_BYTES,
            )
        )
    if hashlib.sha256(raw).hexdigest() != file.get("sha256"):
        raise ProjectError(503, "dependency_unavailable")
    return raw


async def _asked_file(
    tools: Any, name: str, available: dict[str, dict[str, Any]], deadline: float
) -> dict[str, Any]:
    """The file a name says: one of the project, else one this turn wrote.

    A file named by its exact path in the workspace was refused as unknown, with
    the advice to put it in an archive with a command: a single page then reached
    the person inside a ZIP, after five more steps (trials of 2026-12-31)."""
    from services.orchestrator import project_document_tools as documents

    try:
        return _one(name, available)
    except ValueError as unknown:
        path = use_evidence.relative(name)
        if not path or not str(unknown).startswith("unknown_project_file"):
            raise
        try:
            raw = await documents.workspace_bytes(
                tools, path, max(1.0, deadline - time.monotonic())
            )
        except (ValueError, OSError):
            raise unknown from None
        return dict(
            file_id=f"workspace:{path}",
            relative_path=path,
            folder="workspace",
            raw=raw,
        )


async def _publish_written(
    tools: Any, files: list[dict[str, Any]], deadline: float
) -> dict[str, Any]:
    """Files this turn wrote, each published by its path like any other, beside
    the links of those the project already holds."""
    from services.orchestrator import project_document_tools as documents

    written = [file for file in files if "raw" in file]
    held = [file for file in files if "raw" not in file]
    results = [
        await documents.publish_path(
            tools, str(file["relative_path"]), max(1.0, deadline - time.monotonic())
        )
        for file in written
    ]
    if len(results) == 1 and not held:
        return results[0]
    return dict(
        published=results, **(await give(tools, held, deadline) if held else {})
    )


async def _archive(tools: Any, files: list[dict[str, Any]], deadline: float) -> bytes:
    paths = [str(file["relative_path"]) for file in files]
    if len(set(paths)) < len(paths):
        # The same path in two folders: each under the name of its folder.
        paths = [f"{file['folder']}/{file['relative_path']}" for file in files]
    held: list[tuple[str, bytes]] = []
    size = 0
    for path, file in zip(paths, files, strict=True):
        raw = await _bytes(tools, file, deadline)
        size += len(raw)
        if size > file_archive.EXPANDED_BYTES:
            raise ValueError(TOO_LARGE)
        held.append((path, raw))
    return await asyncio.to_thread(file_archive.build, held)


async def publish(tools: Any, value: dict[str, Any], timeout: float) -> dict[str, Any]:
    """publish_document with files, or with the path of an archive."""
    from services.orchestrator import project_document_tools as documents
    from services.orchestrator.file_results import project_deliverable_links
    from services.orchestrator.terminal_client import VerifiedDocument
    from services.orchestrator.work_save import project_file_paths
    from services.retrieval.project_files import UPLOAD_CEILING, reopen_artifact

    deadline = time.monotonic() + timeout
    written: list[str] = []
    execution = tools.execution
    await execution.check()
    path = PurePosixPath(str(value.get("path") or ""))
    built = value.get("files") is None
    if built:
        path = documents.deliverable_path(str(path))
        raw = await documents.workspace_bytes(tools, str(path), timeout)
    else:
        available = await _available(tools)
        files = [
            await _asked_file(tools, name, available, deadline)
            for name in asked(value["files"])
        ]
        files = list({str(file["file_id"]): file for file in files}.values())
        written = [str(file["relative_path"]) for file in files if "raw" in file]
        # An archive this turn built is the file itself, never one more archive.
        ready = len(files) == 1 and written and written[0].lower().endswith(ARCHIVE)
        if written and (ready or path.suffix.lower() != ARCHIVE):
            return await _publish_written(tools, files, deadline)
        if path.suffix.lower() != ARCHIVE:
            return await give(tools, files, deadline)
        path = documents.deliverable_path(str(path))
        raw = await _archive(tools, files, deadline)
    if len(raw) > UPLOAD_CEILING:
        raise ValueError(TOO_LARGE)
    preview = await asyncio.to_thread(reopen_artifact, raw, ARCHIVE)
    folder = await documents.deliverables_folder_of(execution)
    held, path = path, await documents.named_in_project(execution, path, folder)
    existing = await project_file_paths(execution, str(folder["id"]))
    document = VerifiedDocument(raw, preview, hashlib.sha256(raw).hexdigest())
    same = existing.get(f"{folder['id']}/{path}")
    if same is not None and same.get("sha256") == document.sha256:
        # The same files asked again: the archive is already there.
        return await give(tools, [same], deadline)
    delivery = await documents.deliver(
        tools, document, path, folder, existing, "created", [], deadline
    )
    if built:
        documents.published_from_workspace(tools, str(held), raw)
    if isinstance(delivery, dict):
        return delivery
    receipt, note, revised = delivery
    documents.record_delivery(tools, receipt, path, revised)
    said = "" if built else ARCHIVED
    if written:
        said = FROM_WORKSPACE.format(names=json.dumps(written[:NAMES_SAID]))
    return dict(
        deliverable=receipt,
        text=project_deliverable_links(
            receipt, execution.broker.org, execution.broker.project
        ),
        holds=preview.decode().splitlines()[:NAMES_SAID],
        file_version_ids=[receipt["file_version_id"]],
        note=f"{note.get('note', '')} {said}".strip(),
    )
