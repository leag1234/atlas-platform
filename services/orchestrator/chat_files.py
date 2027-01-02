"""The files attached in a chat, given to the Work turn that answers it.

A chat turn that Work answers runs in the person's hidden project. What was
attached is put there first, in a folder of this conversation, and the Work
session starts from it: the workspace holds the files themselves, under their
own names, as it does for the files of a project.
"""

import asyncio
import base64
import binascii
import hashlib
import logging
from collections.abc import Sequence
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlencode
from uuid import uuid4

import aiohttp

from services.orchestrator.documents import Attachment

logger = logging.getLogger(__name__)
# Another turn of the same conversation may have changed the folder meanwhile.
ATTEMPTS = 3


def content(attachment: Attachment) -> bytes:
    data = attachment.file_data
    if data.startswith("data:"):
        data = data.partition(",")[2]
    try:
        return base64.b64decode(data, validate=True)
    except (ValueError, binascii.Error):
        raise RuntimeError("attachment_unreadable") from None


def free_name(name: str, taken: set[str]) -> str:
    """Another file of the same name does not replace the first."""
    path, number = PurePosixPath(name), 2
    while name.casefold() in taken:
        name = f"{path.stem}-{number}{path.suffix}"
        number += 1
    return name


def missing(
    documents: Sequence[Attachment], held: Sequence[dict[str, Any]]
) -> list[tuple[str, bytes]]:
    """What the conversation's folder does not hold yet: (name, bytes)."""
    taken = {str(file["relative_path"]).casefold() for file in held}
    known = {(str(file["relative_path"]).casefold(), file["sha256"]) for file in held}
    found: list[tuple[str, bytes]] = []
    for document in documents:
        name = document.filename.casefold()
        # Attached earlier and spoken of again: Work may have changed it since.
        if document.reused and name in taken:
            continue
        data = content(document)
        key = (name, hashlib.sha256(data).hexdigest())
        if key in known:
            continue
        place = free_name(document.filename, taken)
        taken.add(place.casefold())
        known.add(key)
        found.append((place, data))
    return found


def form(name: str, data: bytes, revision: object) -> tuple[bytes, str]:
    boundary = "atlas" + uuid4().hex
    fields = "".join(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n'
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n{value}\r\n"
        for key, value in (("path", name), ("expected_parent_revision", revision))
    )
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
        'filename="attachment"\r\nContent-Type: application/octet-stream\r\n\r\n'
    )
    return (
        (fields + head).encode() + data + f"\r\n--{boundary}--\r\n".encode(),
        "multipart/form-data; boundary=" + boundary,
    )


async def _listing(
    client: aiohttp.ClientSession, subject: str, path: str
) -> list[dict[str, Any]]:
    from services.orchestrator.chat_work import _public

    status, body = await _public(client, subject, "GET", path)
    if status != 200:
        raise RuntimeError("attachments_unavailable")
    return [item for item in body.get("items", []) if isinstance(item, dict)]


async def _folder(
    client: aiohttp.ClientSession, subject: str, base: str, name: str
) -> dict[str, Any] | None:
    return next(
        (
            folder
            for folder in await _listing(client, subject, base + "/folders")
            if folder.get("name") == name
        ),
        None,
    )


async def place(
    client: aiohttp.ClientSession,
    subject: str,
    base: str,
    conversation: str,
    documents: Sequence[Attachment],
) -> tuple[str, list[dict[str, str]]]:
    """The folder of this conversation's attachments, and every file it holds."""
    from services.orchestrator.chat_work import _public

    name = "chat-" + conversation
    folder = await _folder(client, subject, base, name)
    if folder is None:
        status, folder = await _public(
            client,
            subject,
            "POST",
            base + "/folders",
            dict(name=name, locality="server", model_use="allow"),
        )
        if status != 201:
            raise RuntimeError("attachments_unavailable")
    files = base + "/files?" + urlencode(dict(folder_id=folder["id"]))
    held = await _listing(client, subject, files)
    for path, data in await asyncio.to_thread(missing, documents, held):
        for attempt in range(ATTEMPTS):
            # Every file added is a new revision of its folder.
            current = await _folder(client, subject, base, name)
            if current is None:
                raise RuntimeError("attachments_unavailable")
            status, added = await _public(
                client,
                subject,
                "POST",
                files,
                form=form(path, data, current["revision"]),
            )
            if status == 201:
                held.append(added["file"])
                break
            if status != 409 or attempt == ATTEMPTS - 1:
                logger.warning("chat_files_refused status=%s", status)
                raise RuntimeError("attachment_refused")
    return str(folder["id"]), [
        dict(file_id=str(file["id"]), version_id=str(file["version_id"]))
        for file in held
        if file.get("version_id")
    ]
