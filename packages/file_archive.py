"""An archive of files, built and read by code: the bytes and the relative path
of each file as they are.

Asked for "a ZIP of the four current files", a turn could only write each file
again, and a copy came out altered. Files are put together here from their
stored bytes; the same files give the same archive.
"""

from __future__ import annotations

from collections.abc import Sequence
import io
from pathlib import PurePosixPath
import stat
import zipfile
import zlib

# What an archive may hold: bounds of the reader, whoever built it.
ENTRIES = 2000
EXPANDED_BYTES = 64 * 1024 * 1024
# The date every entry carries: a file's own date is no part of its content.
DATE = (2020, 1, 1, 0, 0, 0)


class ArchiveError(ValueError):
    """Why these files cannot be one archive, or this one cannot be read."""


def build(files: Sequence[tuple[str, bytes]]) -> bytes:
    """A ZIP of these files, each (relative path, bytes)."""
    if sum(len(content) for _, content in files) > EXPANDED_BYTES:
        raise ArchiveError("archive_size_limit")
    made = io.BytesIO()
    with zipfile.ZipFile(made, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files:
            entry = zipfile.ZipInfo(name, DATE)
            entry.external_attr = (stat.S_IFREG | 0o644) << 16
            entry.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(entry, content)
    listed(made.getvalue())
    return made.getvalue()


def listed(raw: bytes) -> str:
    """What an archive holds, one line per file (its path and its size), once
    every file was read and its checksum compared; else an ArchiveError. An
    entry that would be written outside its folder, a link, an encrypted file
    or a size above the bounds is refused."""
    lines: list[str] = []
    seen: set[str] = set()
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        entries = archive.infolist()
        if len(entries) > ENTRIES:
            raise ArchiveError("archive_entries_limit")
        if sum(entry.file_size for entry in entries) > EXPANDED_BYTES:
            raise ArchiveError("archive_size_limit")
        for entry in entries:
            path = PurePosixPath(entry.filename)
            kind = stat.S_IFMT(entry.external_attr >> 16)
            if (
                entry.filename in seen
                or path.is_absolute()
                or not path.parts
                or ".." in path.parts
                or "\\" in entry.filename
                or kind not in (0, stat.S_IFREG, stat.S_IFDIR)
                or entry.flag_bits & 1
            ):
                raise ArchiveError("archive_entry_refused")
            seen.add(entry.filename)
            if entry.is_dir():
                continue
            size = 0
            try:
                with archive.open(entry) as stream:
                    # Read in pieces: a size the header understates stops here.
                    while piece := stream.read(1 << 20):
                        size += len(piece)
                        if size > entry.file_size:
                            raise ArchiveError("archive_entry_refused")
            except (
                NotImplementedError,
                RuntimeError,
                EOFError,
                OSError,
                zlib.error,
            ) as error:
                raise ArchiveError("archive_unreadable") from error
            lines.append(f"{entry.filename} ({size} bytes)")
    if not lines:
        raise ArchiveError("archive_empty")
    return "\n".join(lines)
