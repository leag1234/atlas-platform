"""Standard-library worker sent over stdin/argv to a credential-free container."""

import base64
import codecs
import difflib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import resource
import selectors
import signal
import stat
import subprocess
import tarfile
import time
from typing import Any
import zipfile

MAX_BYTES = 200 * 1024 * 1024
MAX_FILES = 20000
FILE_CAP = 256 * 1024
OUTPUT_CAP = 32768
# What read_beside returns at most: a page and all it loads.
BESIDE_FILES = 200
BESIDE_BYTES = 8 * 1024 * 1024


def target(root: Path, name: str, *, archive_path: bool = False) -> Path:
    path = PurePosixPath(name)
    if path.is_absolute() and not archive_path and ".." not in path.parts:
        try:
            path = path.relative_to("/workspace")
            name = str(path)
        except ValueError:
            raise ValueError("absolute_path_must_be_inside_workspace") from None
    if path.is_absolute() or ".." in path.parts or "\\" in name or "\x00" in name:
        raise ValueError("path_must_be_relative_and_inside_workspace")
    result = root / name
    if not result.resolve().is_relative_to(root.resolve()):
        raise ValueError("path_leaves_workspace")
    if any(p.is_symlink() for p in [result, *result.parents] if p != root):
        raise ValueError("symlinks_are_not_supported")
    return result


def extract(raw: bytes, root: Path) -> int:
    """Validate all entries before extracting; never trust archive extract methods."""
    entries: list[tuple[str, bytes, int]] = []
    total = 0
    count = 0

    def add(name: str, size: int, mode: int, stream: Any, directory: bool) -> None:
        nonlocal total, count
        target(root, name, archive_path=True)
        if ".git" in PurePosixPath(name).parts:
            raise ValueError("archive_git_metadata_rejected")
        count += 1
        total += size
        if total > MAX_BYTES or count > MAX_FILES:
            raise ValueError(
                f"Archive expanded bytes {total}; limit {MAX_BYTES}; entries {count}; limit {MAX_FILES}"
            )
        if directory:
            entries.append((name, b"", -1))
            return
        content = stream.read(size + 1)
        if len(content) != size:
            raise ValueError("archive_size_mismatch")
        entries.append((name, content, mode))

    if zipfile.is_zipfile(io.BytesIO(raw)):
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            for entry in archive.infolist():
                mode = entry.external_attr >> 16
                kind = stat.S_IFMT(mode)
                if kind not in (0, stat.S_IFREG, stat.S_IFDIR):
                    raise ValueError("archive_links_or_special_files_rejected")
                with archive.open(entry) as stream:
                    add(entry.filename, entry.file_size, mode, stream, entry.is_dir())
    else:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as tar:
            for member in tar:
                if not (member.isfile() or member.isdir()):
                    raise ValueError("archive_links_or_special_files_rejected")
                member_stream = tar.extractfile(member) if member.isfile() else None
                add(
                    member.name, member.size, member.mode, member_stream, member.isdir()
                )
    if any(root.iterdir()):
        raise ValueError("workspace_already_initialized")
    for name, content, mode in entries:
        path = target(root, name)
        if mode == -1:
            path.mkdir(parents=True, exist_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            path.chmod(0o755 if mode & 0o111 else 0o644)
    return count


def git(root: Path, *args: str, raw: bool = False) -> str:
    result = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args],
        cwd=root,
        capture_output=True,
        timeout=30,
        text=True,
        # A file in an older encoding keeps its exact bytes: refused, it lost the
        # whole work of the turn (2027-01-02).
        errors="surrogateescape",
    )
    if result.returncode:
        raise ValueError("workspace_git_operation_failed")
    return result.stdout if raw else result.stdout.strip()


def installed(root: Path, names: set[str]) -> set[str]:
    """The directories a tool keeps for itself: by their name, or the marker it
    leaves there (a cache, a Python environment)."""
    found = set()
    for parent, directories, files in os.walk(root, followlinks=False):
        here = Path(parent)
        if here != root and {"CACHEDIR.TAG", "pyvenv.cfg"} & set(files):
            found.add(str(here.relative_to(root)))
            directories.clear()
            continue
        for name in [item for item in directories if item in names]:
            found.add(str((here / name).relative_to(root)))
            directories.remove(name)
        if ".git" in directories:
            directories.remove(".git")
    return found


def followed(root: Path, baseline: str, path: str) -> bool:
    """Whether the workspace started with files in this folder."""
    listed = git(root, "ls-tree", "-r", "-z", baseline, "--", path)
    return any(
        entry and not entry.startswith("160000 ") for entry in listed.split("\0")
    )


def repositories(root: Path, baseline: str) -> set[str]:
    """The folders that are Git repositories of their own, outermost only, save
    those whose files the workspace started with. Git says nothing of what is in
    one, and refuses a whole listing for one without a commit or for a folder named
    inside it."""
    found = set()
    for parent, directories, files in os.walk(root, followlinks=False):
        here = Path(parent)
        if here != root and ".git" in {*directories, *files}:
            name = str(here.relative_to(root))
            if not followed(root, baseline, name):
                found.add(name)
                directories.clear()
        if ".git" in directories:
            directories.remove(".git")
    return found


def changes(root: Path, baseline: str, scope: list[str]) -> list[dict[str, Any]]:
    """Every file added, changed or removed since the baseline: named by Git itself,
    one field each. Read from the text of a diff, a name with a space or an accent
    was not recognised, and its file was never saved (2027-01-02)."""

    def fields(form: str) -> list[str]:
        return git(
            root,
            "diff",
            form,
            "--no-renames",
            "--no-ext-diff",
            "-z",
            baseline,
            "--",
            *scope,
            raw=True,
        ).split("\0")

    listed, counted = fields("--name-status"), fields("--numstat")
    binary = {line[4:] for line in counted if line.startswith("-\t-\t")}
    return [
        {"path": path, "status": status, "binary": path in binary}
        for status, path in zip(listed[::2], listed[1::2])
    ]


def existing(root: Path, name: str) -> Path:
    """The file at this path, or the only one whose path ends with it: from the
    second message on, a project's files lie in the folder of their project, and
    the name the person knows them by is the end of their path."""
    path = target(root, name)
    if path.exists():
        return path
    wanted = path.relative_to(root).parts
    found = []
    for parent, directories, files in os.walk(root):
        directories[:] = [d for d in directories if d not in {".git", "node_modules"}]
        here = Path(parent) / (wanted[-1] if wanted else "")
        if wanted and wanted[-1] in files and not here.is_symlink():
            if here.relative_to(root).parts[-len(wanted) :] == wanted:
                found.append(here)
    if len(found) == 1:
        return target(root, str(found[0].relative_to(root)))
    names = ", ".join(sorted(str(item.relative_to(root)) for item in found)[:5])
    raise ValueError(
        f"No file at {name[:200]}" + (f"; several end so: {names}" if names else "")
    )


def read_text(path: Path) -> str:
    if not path.is_file() or path.stat().st_size > FILE_CAP:
        raise ValueError(f"File must be regular and at most {FILE_CAP} bytes")
    return path.read_text()


def workspace_digest(root: Path) -> str:
    """Hash workspace bytes/modes without trusting a shell-writable Git index.

    It tells whether one command changed a file. Past the bytes and the files read
    here, a file is told by its size and its times, the change time included, which
    no command can set. It never refuses: a folder grown by installed packages
    (a browser, 200 MB) refused every later command, the one that would have
    emptied it too, and the turn went on without a shell."""
    import hashlib

    digest = hashlib.sha256()
    count = size = 0
    for parent, directories, files in os.walk(root, followlinks=False):
        directories[:] = sorted(
            d for d in directories if d not in {".git", "__pycache__", ".pytest_cache"}
        )
        for name in sorted([*directories, *files]):
            path = Path(parent) / name
            state = path.lstat()
            mode = state.st_mode
            count += 1
            digest.update(str(path.relative_to(root)).encode())
            digest.update(str(mode).encode())
            if stat.S_ISREG(mode):
                if size + state.st_size > MAX_BYTES or count > MAX_FILES:
                    told = (
                        state.st_ino,
                        state.st_size,
                        state.st_mtime_ns,
                        state.st_ctime_ns,
                    )
                    digest.update(repr(told).encode())
                    continue
                size += state.st_size
                with path.open("rb") as stream:
                    while chunk := stream.read(65536):
                        digest.update(chunk)
            elif stat.S_ISLNK(mode):
                digest.update(os.readlink(path).encode())
    return digest.hexdigest()


def both_ends(head: bytes, tail: bytes, total: int, cap: int) -> str:
    """A text of total bytes in cap bytes at most, from its first and last cap bytes:
    what a long output says first and what it ends with, where a build or a test run
    names its error. Cut at a line's end where one is near."""
    if total <= cap:
        return head.decode("utf-8", "replace")
    mark = "\n[... {} bytes left out here ...]\n"
    room = cap - len(mark.format(total))
    if room < 2:
        return tail[len(tail) - cap :].decode("utf-8", "replace")
    half, near = room // 2, room // 8
    first, last = head[:half], tail[len(tail) - (room - half) :]
    first = first[: first.rfind(b"\n", half - near) + 1] or first
    last = last[last.find(b"\n", 0, near) + 1 :]
    # A character cut in two is left out whole, on both sides.
    last = last.lstrip(bytes(range(0x80, 0xC0)))
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    shown = decoder.decode(first)
    kept = len(first) - len(decoder.getstate()[0]) + len(last)
    return shown + mark.format(total - kept) + last.decode("utf-8", "replace")


def command(root: Path, text: str, timeout: float, memory_mb: int) -> dict[str, object]:
    before = workspace_digest(root)
    started = time.monotonic()
    # Only the two ends are kept while it runs: a command may write for minutes.
    head, tail = bytearray(), bytearray()
    total = 0
    timed_out = False

    def limits() -> None:
        # Bound memory actually written (data segment and private writable mappings),
        # not address space: Go and Node.js reserve gigabytes of address space at start
        # and abort under any RLIMIT_AS a sandbox can afford. The container memory limit
        # stays the hard ceiling.
        resource.setrlimit(resource.RLIMIT_DATA, (memory_mb * 1024**2,) * 2)
        resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_BYTES,) * 2)
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

    process = subprocess.Popen(
        ["/bin/sh", "-c", text],
        cwd=root,
        env={
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": os.environ.get("HOME", "/tmp"),
            "LANG": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            **{
                key: value
                for key, value in os.environ.items()
                if key
                in {
                    "PIP_CACHE_DIR",
                    "npm_config_prefix",
                    "npm_config_cache",
                    "npm_config_offline",
                    "HTTP_PROXY",
                    "HTTPS_PROXY",
                    "NO_PROXY",
                }
            },
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        preexec_fn=limits,
    )
    assert process.stdout is not None
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        try:
            while selector.get_map():
                if time.monotonic() - started >= timeout:
                    timed_out = True
                    break
                for key, _ in selector.select(min(0.1, timeout)):
                    chunk = os.read(key.fd, 16384)
                    if not chunk:
                        selector.unregister(key.fd)
                        continue
                    total += len(chunk)
                    head.extend(chunk[: OUTPUT_CAP - len(head)])
                    tail.extend(chunk)
                    del tail[: max(0, len(tail) - OUTPUT_CAP)]
        finally:
            # Kill descendants as well, even after a shell exits successfully.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            process.stdout.close()
    return {
        "workspace_changed": before != workspace_digest(root),
        "exit_code": process.returncode,
        "output": both_ends(bytes(head), bytes(tail), total, OUTPUT_CAP),
        "truncated": total > OUTPUT_CAP,
        "timed_out": timed_out,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "timeout_seconds": timeout,
        "memory_mb": memory_mb,
        "output_limit_bytes": OUTPUT_CAP,
    }


def read_beside(root: Path, name: str) -> dict[str, Any]:
    """The files in the folder of this one and below, by their path from that
    folder: what a page opened there can load. Installed packages and version
    control are left out; past the limits, the nearest and smallest come first."""
    folder = target(root, name).parent
    found: list[tuple[int, int, str, Path]] = []
    for parent, directories, files in os.walk(folder):
        directories[:] = sorted(
            d
            for d in directories
            if not d.startswith(".")
            and d not in {"node_modules", "__pycache__"}
            and not (Path(parent) / d).is_symlink()
        )
        for file in files:
            path = Path(parent) / file
            if path.is_symlink() or not path.is_file():
                continue
            inside = path.relative_to(folder)
            found.append(
                (len(inside.parts), path.stat().st_size, inside.as_posix(), path)
            )
            if len(found) >= MAX_FILES:
                directories.clear()
                break
    kept: dict[str, str] = {}
    size = 0
    for _, length, inside_name, path in sorted(found, key=lambda item: item[:3]):
        if len(kept) >= BESIDE_FILES or size + length > BESIDE_BYTES:
            break
        kept[inside_name] = base64.b64encode(path.read_bytes()).decode()
        size += length
    return {"files": kept, "left_out": len(found) - len(kept)}


def perform(root: Path, action: str, args: dict[str, Any]) -> dict[str, Any]:
    if action in {"read_document", "convert_document", "compare_documents"}:
        return document_tool(root, action, args)
    if action == "use_file":
        return use_file_action(root, args)
    if action == "recalculate":
        return recalculate_action(args)
    if action == "import":
        count = extract(base64.b64decode(args["archive"], validate=True), root)
        git(root, "init")
        git(root, "add", "--force", "--all")
        git(
            root,
            "-c",
            "user.name=Atlas",
            "-c",
            "user.email=atlas@localhost",
            "commit",
            "--allow-empty",
            "-m",
            "Imported baseline",
        )
        return {"baseline": git(root, "rev-parse", "HEAD"), "entries": count}
    if action == "list_dir":
        directory = target(root, args.get("path", "."))
        names = sorted(
            p.name + ("/" if p.is_dir() else "") for p in directory.iterdir()
        )
        return {"entries": names[:500], "truncated": len(names) > 500}
    if action == "read_file":
        path = existing(root, args["path"])
        text = read_text(path)
        lines = text.splitlines()
        start, end = args.get("start_line", 1), args.get("end_line", 200)
        if not 1 <= start <= end or end - start > 1000:
            raise ValueError("line_range_invalid_or_exceeds_1001_lines")
        output = "\n".join(
            f"{n}: {lines[n - 1]}" for n in range(start, min(end, len(lines)) + 1)
        )
        return {
            "output": output[:OUTPUT_CAP],
            "truncated": len(output) > OUTPUT_CAP,
            "total_lines": len(lines),
            **(
                {"path": str(path.relative_to(root))}
                if path != target(root, args["path"])
                else {}
            ),
        }
    if action == "read_file_bytes":
        path = target(root, args["path"])
        if path.stat().st_size > 16 * 1024 * 1024:
            raise ValueError("file_size_limit")
        return {"content": base64.b64encode(path.read_bytes()).decode()}
    if action == "read_beside":
        return read_beside(root, args["path"])
    if action == "read_copies":
        # The files that exist among these paths, and when each was written.
        copies: dict[str, Any] = {}
        for name in args["paths"]:
            path = target(root, name)
            if path.is_file() and path.stat().st_size <= 16 * 1024 * 1024:
                copies[name] = {
                    "content": base64.b64encode(path.read_bytes()).decode(),
                    "modified": path.stat().st_mtime,
                }
        return {"copies": copies}
    if action == "update_copies":
        # The files that exist among these paths take this content; none is made.
        content = base64.b64decode(args["content"], validate=True)
        updated_paths: list[str] = []
        for name in args["paths"]:
            path = target(root, name)
            if ".git" in path.relative_to(root).parts:
                raise ValueError("git_metadata_edit_rejected")
            if path.is_file():
                if path.read_bytes() != content:
                    path.write_bytes(content)
                updated_paths.append(name)
        return {"updated": updated_paths}
    if action == "search":
        needle = args["pattern"]
        results: list[str] = []
        size = 0
        scanned = 0
        for parent, directories, files in os.walk(target(root, args.get("path", "."))):
            directories[:] = [
                d
                for d in directories
                if d != ".git" and not (Path(parent) / d).is_symlink()
            ]
            for name in files:
                scanned += 1
                if scanned > MAX_FILES:
                    return {"matches": results, "truncated": True}
                path = Path(parent) / name
                if (
                    path.is_symlink()
                    or not path.is_file()
                    or path.stat().st_size > FILE_CAP
                ):
                    continue
                try:
                    lines = path.read_text().splitlines()
                except UnicodeDecodeError:
                    continue
                for number, line in enumerate(lines, 1):
                    if needle in line:
                        row = f"{path.relative_to(root)}:{number}:{line}"[:2000]
                        size += len(row)
                        if size > OUTPUT_CAP or len(results) >= 200:
                            return {"matches": results, "truncated": True}
                        results.append(row)
        return {"matches": results, "truncated": False}
    if action == "skill_resource":
        path = target(root, args["path"])
        if not args["path"].startswith(".atlas-skills/"):
            raise ValueError("invalid_skill_resource_path")
        content = base64.b64decode(args["content"], validate=True)
        if len(content) > FILE_CAP:
            raise ValueError("skill_resource_size_limit")
        path.parent.mkdir(parents=True, exist_ok=True)
        # Never overwrite a workspace file or follow a link planted by a script.
        if path.exists():
            if (
                not path.is_file()
                or path.stat().st_size != len(content)
                or path.read_bytes() != content
            ):
                raise ValueError("skill_resource_conflict")
            return {"path": args["path"], "size_bytes": len(content)}
        with path.open("xb") as stream:
            stream.write(content)
        return {"path": args["path"], "size_bytes": len(content)}
    if action in {"edit_file", "write_file"}:
        path = target(root, args["path"])
        if ".git" in path.relative_to(root).parts:
            raise ValueError("git_metadata_edit_rejected")
        old = read_text(path) if path.exists() else ""
        if action == "edit_file":
            before = args["old_text"]
            if not before and not old:
                # Agents commonly create a file with an empty old_text: allowed only
                # when the file is missing or empty, never to overwrite content.
                updated = args["new_text"]
            elif not before or old.count(before) != 1:
                raise ValueError("old_text_must_exist_exactly_once")
            else:
                updated = old.replace(before, args["new_text"], 1)
        else:
            updated = args["content"]
        if len(updated.encode()) > FILE_CAP:
            raise ValueError(f"File bytes {len(updated.encode())}; limit {FILE_CAP}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(updated)
        diff = "".join(
            difflib.unified_diff(
                old.splitlines(True),
                updated.splitlines(True),
                fromfile=args["path"],
                tofile=args["path"],
            )
        )
        return {"diff": diff[:8000], "truncated": len(diff) > 8000}
    if action == "run_command":
        return command(
            root,
            args["command"],
            # No ceiling here: the caller knows the time its turn has left.
            max(0.01, float(args.get("timeout_seconds", 30))),
            min(512, max(32, int(args.get("memory_mb", 512)))),
        )
    if action == "export":
        baseline = args["baseline"]
        if not re.fullmatch(r"[a-f0-9]{40,64}", baseline):
            raise ValueError("invalid_baseline")
        # To save a turn's work: without what its tools installed, and a link
        # is left out. One link of a package installed to test a page (npm
        # writes some) refused the whole export, and the work was lost.
        saves = "without" in args
        left = installed(root, set(args.get("without") or ())) if saves else set()
        if args.get("tracked") is True:
            # A repository may hold a folder of this name itself: it stays.
            left = {path for path in left if not followed(root, baseline, path)}
        own = repositories(root, baseline)
        scope = [".", *(f":(exclude,literal){path}" for path in sorted(left | own))]
        git(root, "add", "--force", "-N", "--all", "--", *scope)
        patch = git(
            root,
            "diff",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            "--binary",
            baseline,
            "--",
            *scope,
            raw=True,
        )
        archive_bytes = io.BytesIO()
        size = 0
        count = 0
        with tarfile.open(
            fileobj=archive_bytes, mode="w:gz", dereference=False
        ) as archive:
            for parent, directories, files in os.walk(root, followlinks=False):
                directories[:] = [
                    name
                    for name in directories
                    if str((Path(parent) / name).relative_to(root)) not in left
                ]
                for name in [*directories, *files]:
                    path = Path(parent) / name
                    mode = path.lstat().st_mode
                    if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                        if saves and args.get("tracked") is not True:
                            continue
                        raise ValueError(
                            "export_links_or_special_files_rejected: "
                            + str(path.relative_to(root))[:200]
                        )
                    size += path.stat().st_size if path.is_file() else 0
                    count += 1
                    if size > MAX_BYTES or count > MAX_FILES:
                        raise ValueError(
                            f"Export bytes {size}; limit {MAX_BYTES}; entries {count}; limit {MAX_FILES}"
                        )
                    archive.add(
                        path, arcname=str(path.relative_to(root)), recursive=False
                    )
        return {
            "archive": base64.b64encode(archive_bytes.getvalue()).decode(),
            "patch": patch or "\n",
            "changes": changes(root, baseline, scope)
            + [
                {"path": path + "/", "status": "A", "binary": False}
                for path in sorted(own)
            ],
        }
    raise ValueError("unknown_code_tool")


def document_tool(root: Path, action: str, args: dict[str, Any]) -> dict[str, Any]:
    from packages.attachment_reader import failure_reason

    try:
        if action == "compare_documents":
            left = document_read(args["left"])
            right = document_read(args["right"])
            changes = []
            left_segments, right_segments = left["segments"], right["segments"]
            matcher = difflib.SequenceMatcher(
                a=[
                    json.dumps(
                        {k: v for k, v in item.items() if k != "locator"},
                        sort_keys=True,
                    )
                    for item in left_segments
                ],
                b=[
                    json.dumps(
                        {k: v for k, v in item.items() if k != "locator"},
                        sort_keys=True,
                    )
                    for item in right_segments
                ],
                autojunk=False,
            )
            size = 0
            truncated = False
            for kind, a, b, c, d in matcher.get_opcodes():
                if kind == "equal":
                    continue
                change = dict(
                    kind=kind, left=left_segments[a:b], right=right_segments[c:d]
                )
                count = len(json.dumps(change, ensure_ascii=False))
                if size + count > 24000:
                    truncated = True
                    break
                size += count
                changes.append(change)
            return dict(
                left=dict(
                    file_id=args["left"]["file_id"],
                    version=args["left"]["version"],
                    coverage=left["coverage"],
                    next_cursor=left["next_cursor"],
                ),
                right=dict(
                    file_id=args["right"]["file_id"],
                    version=args["right"]["version"],
                    coverage=right["coverage"],
                    next_cursor=right["next_cursor"],
                ),
                changes=changes,
                complete=left["coverage"]["complete"]
                and right["coverage"]["complete"]
                and not truncated,
                truncated=truncated,
                warnings=list(dict.fromkeys(left["warnings"] + right["warnings"])),
            )
        if action == "read_document":
            return document_read(args)
        return document_convert(root, args)
    except Exception as exc:
        # Third-party parser messages can contain source bytes. Only our bounded
        # validation errors are returned verbatim; unexpected failures are typed.
        if type(exc) is ValueError and str(exc).startswith(
            (
                "Document ",
                "Package ",
                "Expanded document ",
                "Extraction ",
                "Located unit ",
                "Conversion ",
                "Unsupported ",
                "Invalid ",
                "Duplicate ",
                "Active ",
                "External ",
                "DTD ",
                "Macros ",
                "Encrypted ",
                "Cell ",
                "Reversed ",
                "Unknown document ",
            )
        ):
            return dict(error=str(exc))
        return dict(error=failure_reason(exc))


def document_bytes(args: dict[str, Any]) -> bytes:
    from packages.attachment_reader import MAX_BYTES as DOCUMENT_BYTES

    encoded = args["content"]
    if len(encoded) > (DOCUMENT_BYTES + 2) // 3 * 4:
        raise ValueError("Document encoded bytes exceed 16 MiB input limit")
    return base64.b64decode(encoded, validate=True)


def document_read(args: dict[str, Any]) -> dict[str, Any]:
    from packages.attachment_reader import read_structured

    result = read_structured(
        document_bytes(args),
        args["extension"],
        args.get("selector"),
        args.get("cursor"),
    )
    return dict(result, file_id=args["file_id"], version=args["version"])


def document_convert(root: Path, args: dict[str, Any]) -> dict[str, Any]:
    import csv
    import hashlib
    from uuid import uuid4
    from packages.attachment_reader import structured_units, select_units, cell_position

    extension, output = args["extension"], args["target"]
    supported = {
        ".pdf": {"text", "markdown"},
        ".docx": {"text", "pdf"},
        ".xlsx": {"csv", "pdf"},
    }
    if (
        output not in supported.get(extension, set())
        or args.get("options", {}).get("fidelity", "text") != "text"
    ):
        raise ValueError("Unsupported conversion fidelity or format")
    units, warnings = structured_units(document_bytes(args), extension)
    selected = select_units(units, args.get("selector", {}))
    if not selected:
        raise ValueError("Conversion contains no text units")
    if output == "csv":
        sheets = {item["locator"]["sheet"] for item in selected}
        if len(sheets) != 1:
            raise ValueError("Conversion to CSV requires exactly one selected sheet")
        cells = {cell_position(item["locator"]["cell"]): item for item in selected}
        rows = [position[0] for position in cells]
        columns = [position[1] for position in cells]
        minimum_row, maximum_row = min(rows), max(rows)
        minimum_column, maximum_column = min(columns), max(columns)
        area = (maximum_row - minimum_row + 1) * (maximum_column - minimum_column + 1)
        if area > 100000:
            raise ValueError(f"Conversion cells: {area}; limit 100000")
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)
        for row in range(minimum_row, maximum_row + 1):
            values = []
            for column in range(minimum_column, maximum_column + 1):
                item = cells.get((row, column), {})
                value = (
                    item.get("cached_value")
                    if item.get("formula") is not None
                    else item.get("text", "")
                )
                text = str(value) if value is not None else ""
                # Keep generated CSV inert when opened in spreadsheet software.
                if text.lstrip().startswith(("=", "+", "-", "@")) or text.startswith(
                    ("\t", "\r", "\n")
                ):
                    text = "'" + text
                values.append(text)
            writer.writerow(values)
        raw = stream.getvalue().encode("utf-8")
        warnings.append(
            "CSV uses cached formula values; missing caches become empty cells; formula-like strings are escaped; origin is the minimum selected row and column"
        )
    elif output == "pdf":
        from pypdf import PdfReader, PdfWriter
        from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject
        import textwrap

        writer_pdf = PdfWriter()
        lines: list[str] = []
        for unit in selected:
            text = (
                json.dumps(unit["locator"], ensure_ascii=True)
                + "\n"
                + str(unit["text"])
            )
            try:
                text.encode("cp1252")
            except UnicodeEncodeError:
                raise ValueError(
                    "Unsupported PDF text fidelity: characters require an unavailable embedded font"
                ) from None
            for line in text.splitlines():
                lines.extend(
                    textwrap.wrap(
                        line.expandtabs(4), width=85, replace_whitespace=False
                    )
                    or [""]
                )
        page_count = (len(lines) + 53) // 54
        if page_count > 1000:
            raise ValueError(f"Conversion pages: {page_count}; limit 1000")
        for offset in range(0, len(lines), 54):
            page = writer_pdf.add_blank_page(width=595, height=842)
            font = DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/Font"),
                    NameObject("/Subtype"): NameObject("/Type1"),
                    NameObject("/BaseFont"): NameObject("/Helvetica"),
                    NameObject("/Encoding"): NameObject("/WinAnsiEncoding"),
                }
            )
            page[NameObject("/Resources")] = DictionaryObject(
                {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
            )
            stream_object = DecodedStreamObject()
            commands = ["BT /F1 10 Tf 35 800 Td 14 TL"]
            commands.extend(
                "<" + line.encode("cp1252").hex() + "> Tj T*"
                for line in lines[offset : offset + 54]
            )
            commands.append("ET")
            stream_object.set_data("\n".join(commands).encode("ascii"))
            page[NameObject("/Contents")] = writer_pdf._add_object(stream_object)
        stream_bytes = io.BytesIO()
        writer_pdf.write(stream_bytes)
        raw = stream_bytes.getvalue()
        if len(PdfReader(io.BytesIO(raw), strict=True).pages) != page_count:
            raise ValueError("Conversion PDF validation failed")
        warnings.append(
            "PDF is a text reflow with locators; original layout, graphics and pagination are not preserved"
        )
    else:
        chunks = []
        for unit in selected:
            heading = json.dumps(unit["locator"], ensure_ascii=False)
            chunks.append(
                ("## " if output == "markdown" else "")
                + heading
                + "\n"
                + str(unit["text"])
            )
        raw = "\n\n".join(chunks).encode("utf-8")
        warnings.append("Text conversion excludes graphics and original layout")
    if len(raw) > 16 * 1024 * 1024:
        raise ValueError(f"Conversion bytes: {len(raw)}; limit 16777216")
    total = count = 0
    for parent, directories, names in os.walk(root):
        directories[:] = [
            name
            for name in directories
            if name != ".git" and not (Path(parent) / name).is_symlink()
        ]
        for name in names:
            path = Path(parent) / name
            if path.is_file() and not path.is_symlink():
                total += path.stat().st_size
                count += 1
    if total + len(raw) > MAX_BYTES or count + 1 > MAX_FILES:
        raise ValueError(
            f"Conversion workspace bytes: {total + len(raw)}; limit {MAX_BYTES}; entries: {count + 1}; limit {MAX_FILES}"
        )
    suffix = {"text": "txt", "markdown": "md", "csv": "csv", "pdf": "pdf"}[output]
    staged = str(uuid4())
    destination = target(root, "outputs/" + staged + "." + suffix)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("xb") as handle:
        handle.write(raw)
    return dict(
        staged_id=staged,
        path=str(destination.relative_to(root)),
        size_bytes=len(raw),
        sha256=hashlib.sha256(raw).hexdigest(),
        mime={
            "text": "text/plain",
            "markdown": "text/markdown",
            "csv": "text/csv",
            "pdf": "application/pdf",
        }[output],
        source=dict(file_id=args["file_id"], version=args["version"]),
        coverage=dict(
            total_units=len(units),
            selected_units=len(selected),
            converted_units=len(selected),
            complete=True,
            scope="selected stored text units",
        ),
        validation=dict(readable=True, fidelity="text", published=False),
        warnings=warnings[:20],
    )


# use_file: open a workspace file as the person will, without changing it. A
# spreadsheet is recalculated by the office engine (after optional edits on a
# copy); a document or deck is laid out into pages. Everything runs on copies
# in a temporary folder; rendered pages go to out/use/ in the workspace.
USE_SECONDS = 60.0
USE_FORMULAS = 150
USE_READ_CELLS = 500
USE_TEXT = 4000
USE_PAGE_TEXT = 600
USE_PAGES = 20
USE_SCAN_CELLS = 400000
USE_KINDS = {
    ".xlsx": "spreadsheet",
    ".xlsm": "spreadsheet",
    ".ods": "spreadsheet",
    ".docx": "pages",
    ".odt": "pages",
    ".pptx": "pages",
    ".odp": "pages",
    ".pdf": "pages",
}
# The office engine recalculates every formula when it loads a file (0 =
# always), never trusting the values cached in it.
RECALC_PROFILE = """<?xml version="1.0" encoding="UTF-8"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry" xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
<item oor:path="/org.openoffice.Office.Calc/Formula/Load"><prop oor:name="OOXMLRecalcMode" oor:op="fuse"><value>0</value></prop></item>
<item oor:path="/org.openoffice.Office.Calc/Formula/Load"><prop oor:name="ODFRecalcMode" oor:op="fuse"><value>0</value></prop></item>
</oor:items>
"""


class UseError(ValueError):
    """A bounded, model-readable reason use_file could not open the file."""


def use_bounded(argv: list[str], seconds: float, cwd: Path) -> None:
    """Run a helper program in its own process group, killed at the deadline."""
    if seconds <= 1:
        raise UseError("use_file_timeout")
    process = subprocess.Popen(
        argv,
        cwd=cwd,
        env={
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": str(cwd),
            "LANG": "C.UTF-8",
        },
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        process.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        raise UseError("use_file_timeout") from None
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


def office_convert(
    sources: list[Path], to: str, outdir: Path, work: Path, deadline: float
) -> list[Path]:
    """Open each file in the office engine (formulas recalculated) and save it
    as `to` in outdir. Returns the converted files, in the order given."""
    import shutil

    program = shutil.which("soffice") or shutil.which("libreoffice")
    if program is None:
        raise UseError("office_engine_unavailable")
    profile = work / "profile"
    user = profile / "user"
    user.mkdir(parents=True, exist_ok=True)
    (user / "registrymodifications.xcu").write_text(RECALC_PROFILE)
    outdir.mkdir(parents=True, exist_ok=True)
    use_bounded(
        [
            program,
            "-env:UserInstallation=" + profile.as_uri(),
            "--headless",
            "--norestore",
            "--nolockcheck",
            "--convert-to",
            to,
            "--outdir",
            str(outdir),
            *[str(source) for source in sources],
        ],
        deadline - time.monotonic(),
        work,
    )
    results = [outdir / (source.stem + "." + to.split(":", 1)[0]) for source in sources]
    if not all(result.is_file() and result.stat().st_size for result in results):
        raise UseError("office_conversion_failed")
    return results


def use_plain(value: Any) -> Any:
    """A cell value as JSON: dates as ISO text, non-finite numbers as text."""
    import math

    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def use_formula_text(value: Any) -> str | None:
    """The formula a cell holds (openpyxl, not data_only), else None."""
    text = getattr(value, "text", None)  # array formulas
    if isinstance(text, str):
        return text if text.startswith("=") else "=" + text
    if isinstance(value, str) and value.startswith("="):
        return value
    return None


def use_formulas(book: Any) -> tuple[dict[str, str], bool]:
    """Every formula cell by "Sheet!A1", and whether the scan stopped early."""
    found: dict[str, str] = {}
    scanned = 0
    for sheet in book.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                scanned += 1
                if scanned > USE_SCAN_CELLS:
                    return found, True
                formula = use_formula_text(cell.value)
                if formula is not None:
                    found[sheet.title + "!" + cell.coordinate] = formula
    return found, False


def use_sheet(book: Any, name: str | None) -> Any:
    if name is None or name == "":
        return book.active
    # Excel compares sheet names without case: 'q1'!B2 reads sheet Q1.
    folded = {title.casefold(): title for title in book.sheetnames}
    if name.casefold() not in folded:
        raise UseError(
            "unknown_sheet: " + name + "; sheets: " + ", ".join(book.sheetnames)[:500]
        )
    return book[folded[name.casefold()]]


def use_split(book: Any, reference: str) -> tuple[Any, str]:
    """ "Sheet!A1:B4", "'My sheet'!C3" or "A1" (active sheet)."""
    sheet_name, mark, cells = reference.rpartition("!")
    if not mark:
        return book.active, reference
    if len(sheet_name) > 1 and sheet_name[0] == sheet_name[-1] == "'":
        sheet_name = sheet_name[1:-1].replace("''", "'")
    return use_sheet(book, sheet_name), cells


def use_read(book: Any, references: list[str]) -> tuple[dict[str, Any], bool]:
    from openpyxl.utils.cell import range_boundaries

    values: dict[str, Any] = {}
    count = 0
    for reference in references:
        sheet, cells = use_split(book, reference)
        try:
            low_col, low_row, high_col, high_row = range_boundaries(cells.upper())
        except ValueError:
            raise UseError("invalid_cell_reference: " + reference[:100]) from None
        if None in (low_col, low_row, high_col, high_row):
            raise UseError("invalid_cell_reference: " + reference[:100])
        for row in sheet.iter_rows(
            min_row=low_row, max_row=high_row, min_col=low_col, max_col=high_col
        ):
            for cell in row:
                count += 1
                if count > USE_READ_CELLS:
                    return values, True
                values[sheet.title + "!" + cell.coordinate] = use_plain(cell.value)
    return values, False


def use_values(path: Path, keys: list[str]) -> dict[str, Any]:
    import openpyxl

    book = openpyxl.load_workbook(path, data_only=True, read_only=False)
    values: dict[str, Any] = {}
    for key in keys:
        sheet_name, _, coordinate = key.rpartition("!")
        values[key] = (
            use_plain(book[sheet_name][coordinate].value)
            if sheet_name in book.sheetnames
            else None
        )
    return values


def use_spreadsheet(
    source: Path, args: dict[str, Any], work: Path, deadline: float
) -> tuple[dict[str, Any], Path]:
    """Recalculate the file, and a copy with the edits applied, then compare."""
    import openpyxl
    from openpyxl.cell.cell import ERROR_CODES

    inputs = work / "in"
    inputs.mkdir()
    if source.suffix.lower() == ".ods":
        # openpyxl reads the Office Open XML form only.
        (base,) = office_convert([source], "xlsx", work / "ods", work, deadline)
    else:
        base = source
    before = inputs / "before.xlsx"
    shutil_copy(base, before)
    book = openpyxl.load_workbook(before)
    formulas, scan_truncated = use_formulas(book)
    edits = args.get("edits") or []
    applied: list[dict[str, Any]] = []
    paths = [before]
    if edits:
        for edit in edits:
            sheet = use_sheet(book, edit.get("sheet"))
            cell = sheet[str(edit["cell"]).upper()]
            applied.append(
                {
                    "cell": sheet.title + "!" + cell.coordinate,
                    "before": use_plain(cell.value),
                    "after": use_plain(edit.get("value")),
                }
            )
            cell.value = edit.get("value")
        after = inputs / "after.xlsx"
        book.save(after)
        paths.append(after)
        # A formula an edit wrote is a formula cell of the edited file.
        formulas, scan_truncated = use_formulas(book)
    converted = office_convert(paths, "xlsx", work / "out", work, deadline)
    keys = list(formulas)
    before_values = use_values(converted[0], keys)
    after_values = use_values(converted[-1], keys)
    result: dict[str, Any] = {
        "kind": "spreadsheet",
        "recalculated": True,
        "sheets": book.sheetnames[:50],
        "formula_cells": len(formulas),
    }
    listing = [
        {"cell": key, "formula": formulas[key][:120], "value": after_values[key]}
        for key in keys[:USE_FORMULAS]
    ]
    result["formulas"] = listing
    result["formulas_truncated"] = len(keys) > USE_FORMULAS or scan_truncated
    errors = [
        {"cell": key, "value": after_values[key]}
        for key in keys
        if isinstance(after_values[key], str) and after_values[key] in ERROR_CODES
    ]
    result["formula_errors"] = errors[:USE_FORMULAS]
    if edits:
        result["edits"] = applied
        changed = [
            {"cell": key, "before": before_values[key], "after": after_values[key]}
            for key in keys
            if before_values[key] != after_values[key]
        ]
        result["changed"] = changed[:USE_FORMULAS]
        result["changed_count"] = len(changed)
        result["unchanged_count"] = len(keys) - len(changed)
    references = args.get("read") or []
    if references:
        read_book = openpyxl.load_workbook(converted[-1], data_only=True)
        result["read"], result["read_truncated"] = use_read(read_book, references)
        if edits:
            result["read_before"], _ = use_read(
                openpyxl.load_workbook(converted[0], data_only=True), references
            )
    return result, converted[-1]


def shutil_copy(source: Path, destination: Path) -> None:
    import shutil

    shutil.copyfile(source, destination)


def use_pages(source: Path, work: Path, deadline: float) -> tuple[dict[str, Any], Path]:
    """Lay the file out as pages (the office engine), count and read them."""
    from pypdf import PdfReader

    suffix = source.suffix.lower()
    if suffix == ".pdf":
        pdf = source
    else:
        (pdf,) = office_convert([source], "pdf", work / "pdf", work, deadline)
    reader = PdfReader(str(pdf))
    pages = []
    total = 0
    for number, page in enumerate(reader.pages[:USE_PAGES], 1):
        try:
            text = " ".join((page.extract_text() or "").split())
        except Exception:  # noqa: BLE001 - a page without readable text
            text = ""
        excerpt = text[: max(0, min(USE_PAGE_TEXT, USE_TEXT - total))]
        total += len(excerpt)
        pages.append({"page": number, "chars": len(text), "text": excerpt})
    result: dict[str, Any] = {
        "kind": "pages",
        "page_count": len(reader.pages),
        "pages": pages,
        "pages_truncated": len(reader.pages) > USE_PAGES,
        "empty_pages": [item["page"] for item in pages if not item["chars"]],
    }
    if suffix == ".pptx":
        from pptx import Presentation

        deck = Presentation(str(source))
        hidden = sum(1 for slide in deck.slides if slide._element.get("show") == "0")
        result["slide_count"] = len(deck.slides)
        result["hidden_slides"] = hidden
    return result, pdf


def use_render(
    root: Path, pdf: Path, stem: str, digest: str, work: Path, deadline: float
) -> dict[str, Any]:
    """Draw the pages as PNG images under out/use/ (at most USE_PAGES)."""
    import shutil

    program = shutil.which("pdftoppm")
    if program is None:
        return {"render_error": "renderer_unavailable"}
    frames = work / "frames"
    frames.mkdir()
    use_bounded(
        [
            program,
            "-png",
            "-r",
            "60",
            "-f",
            "1",
            "-l",
            str(USE_PAGES),
            str(pdf),
            str(frames / "p"),
        ],
        deadline - time.monotonic(),
        work,
    )
    images = []
    for number, frame in enumerate(sorted(frames.glob("p*.png")), 1):
        name = "out/use/" + stem[:60] + "-" + digest[:8] + "-" + str(number) + ".png"
        destination = target(root, name)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(frame, destination)
        images.append("/workspace/" + name)
    return {"rendered": images}


def use_file(root: Path, args: dict[str, Any]) -> dict[str, Any]:
    import hashlib
    import shutil
    import tempfile

    source = target(root, args["path"])
    if not source.is_file():
        raise UseError("file_not_found: " + str(args["path"])[:200])
    kind = USE_KINDS.get(source.suffix.lower())
    if kind is None:
        raise UseError(
            "unsupported_file_type: "
            + source.suffix.lower()[:20]
            + "; supported: "
            + ", ".join(USE_KINDS)
            + "; an HTML app is opened with use_app"
        )
    if source.stat().st_size > 64 * 1024 * 1024:
        raise UseError("file_size_limit")
    original = source.read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    deadline = time.monotonic() + min(
        USE_SECONDS, float(args.get("timeout_seconds") or USE_SECONDS)
    )
    work = Path(tempfile.mkdtemp(prefix="atlas-use-"))
    try:
        # The tools never see the original: a copy keeps its name for the
        # office engine, which names its output after the input.
        copy = work / ("file" + source.suffix.lower())
        copy.write_bytes(original)
        if kind == "spreadsheet":
            result, laid_out = use_spreadsheet(copy, args, work, deadline)
            if args.get("render"):
                (pdf,) = office_convert(
                    [laid_out], "pdf", work / "render", work, deadline
                )
                result.update(
                    use_render(root, pdf, source.stem, digest, work, deadline)
                )
                result["rendered_state"] = (
                    "after_edits" if args.get("edits") else "file"
                )
        else:
            if args.get("edits"):
                raise UseError("edits_apply_to_spreadsheets_only")
            result, pdf = use_pages(copy, work, deadline)
            if args.get("render"):
                result.update(
                    use_render(root, pdf, source.stem, digest, work, deadline)
                )
    finally:
        shutil.rmtree(work, ignore_errors=True)
    unchanged = hashlib.sha256(source.read_bytes()).hexdigest() == digest
    return {
        "path": str(source.relative_to(root)),
        "sha256": digest,
        "size_bytes": len(original),
        "original_unchanged": unchanged,
        **result,
    }


def use_file_action(root: Path, args: dict[str, Any]) -> dict[str, Any]:
    """use_file with every failure as a bounded error the model can act on.
    Third-party parser messages can contain file bytes: only the class name of
    an unexpected failure is returned."""
    try:
        return use_file(root, args)
    except UseError as exc:
        return {"error": str(exc)[:600], "path": str(args.get("path", ""))[:1000]}
    except ValueError as exc:
        if str(exc).startswith(("path_", "absolute_path_", "symlinks_")):
            return {"error": str(exc)}
        return {"error": "file_unreadable", "detail": type(exc).__name__}
    except Exception as exc:  # noqa: BLE001 - corrupt files raise anything
        return {"error": "file_unreadable", "detail": type(exc).__name__}


# Two values of one formula cell are the same result (the engine and the
# writer of the file may round the last digits differently).
RECALC_TOLERANCE = 1e-9


def recalc_same(before: Any, after: Any) -> bool:
    import math

    if before in (None, "") and after in (None, ""):
        return True
    numbers = (int, float)
    if (
        isinstance(before, numbers)
        and isinstance(after, numbers)
        and not isinstance(before, bool)
        and not isinstance(after, bool)
    ):
        return math.isclose(
            before, after, rel_tol=RECALC_TOLERANCE, abs_tol=RECALC_TOLERANCE
        )
    return bool(before == after)


def recalculate(args: dict[str, Any]) -> dict[str, Any]:
    """A workbook as the office engine computes it (use_file's recalculation).

    The bytes come in the arguments; nothing in the workspace is read or
    written. When every formula cell already holds the value the engine
    computes, the workbook is kept as it is ("recalculated": false); otherwise
    the engine's file is returned, once it is checked to keep the sheets and
    the formulas of the workbook.
    """
    import hashlib
    import shutil
    import tempfile

    import openpyxl

    raw = base64.b64decode(str(args["content"]), validate=True)
    if not 0 < len(raw) <= 16 * 1024 * 1024:
        raise UseError("file_size_limit")
    deadline = time.monotonic() + min(
        USE_SECONDS, float(args.get("timeout_seconds") or USE_SECONDS)
    )
    work = Path(tempfile.mkdtemp(prefix="atlas-recalc-"))
    try:
        source = work / "file.xlsx"
        source.write_bytes(raw)
        book = openpyxl.load_workbook(source)
        formulas, truncated = use_formulas(book)
        keys = list(formulas)
        if not keys:
            return {"recalculated": False, "formula_cells": 0}
        before = use_values(source, keys)
        (converted,) = office_convert([source], "xlsx", work / "out", work, deadline)
        after = use_values(converted, keys)
        missing = sum(1 for key in keys if before[key] in (None, ""))
        changed = sum(1 for key in keys if not recalc_same(before[key], after[key]))
        counts = {
            "formula_cells": len(keys),
            "missing": missing,
            "changed": changed,
            "scan_truncated": truncated,
        }
        if not changed:
            return {"recalculated": False, **counts}
        again = openpyxl.load_workbook(converted)
        kept, _ = use_formulas(again)
        if again.sheetnames != book.sheetnames or len(kept) < len(keys):
            raise UseError("recalculation_changed_the_workbook")
        content = converted.read_bytes()
        return {
            "recalculated": True,
            "content": base64.b64encode(content).decode(),
            "sha256": hashlib.sha256(content).hexdigest(),
            **counts,
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


def recalculate_action(args: dict[str, Any]) -> dict[str, Any]:
    """recalculate with every failure as a bounded error (use_file_action)."""
    try:
        return recalculate(args)
    except UseError as exc:
        return {"error": str(exc)[:600]}
    except Exception as exc:  # noqa: BLE001 - corrupt files raise anything
        return {"error": "file_unreadable", "detail": type(exc).__name__}


if __name__ == "__main__":
    payload = json.load(__import__("sys").stdin)
    try:
        result = perform(Path("/workspace"), payload["action"], payload["args"])
    except (
        ValueError,
        OSError,
        KeyError,
        TypeError,
        tarfile.TarError,
        zipfile.BadZipFile,
        subprocess.TimeoutExpired,
    ) as exc:
        result = {"error": str(exc)}
    print(json.dumps(result))
