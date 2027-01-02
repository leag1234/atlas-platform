"""POSIX target helper, transmitted as source; never contains credentials.

The detached watchdog survives SSH loss, records process identity before work,
and kills the entire command group on timeout/cancel. No command is replayed.
"""

from __future__ import annotations

import base64
import glob
import hashlib
import json
import os
from pathlib import Path
import signal
import selectors
import stat
import subprocess
import sys
import time
from typing import Any

MAX_LOG = 16 * 1024 * 1024
MAX_FETCH = 16 * 1024 * 1024


def darwin_started(pid: int) -> str | None:
    """When a process of this user started, from the system itself.

    `ps` is a privileged program: the sandbox of the desktop application refuses
    it, and every command then failed on a Mac (2026-12-17).
    """
    import ctypes
    import struct

    information = ctypes.create_string_buffer(136)  # struct proc_bsdinfo
    library = ctypes.CDLL("/usr/lib/libproc.dylib")
    size = library.proc_pidinfo(pid, 3, ctypes.c_uint64(0), information, 136)
    if size != 136:
        return None
    return "{}.{:06d}".format(*struct.unpack_from("=QQ", information.raw, 120))


def over(root: Path, quota: int) -> bool:
    """Whether the files take more than the space granted. Their number is no limit:
    the packages of an ordinary web project are more than 20000, and its build was
    stopped."""
    size = 0
    for parent, _, names in os.walk(root):
        for name in names:
            try:
                status = os.lstat(os.path.join(parent, name))
            except FileNotFoundError:
                continue
            if stat.S_ISREG(status.st_mode):
                size += status.st_size
        if size > quota:
            return True
    return False


def process_identity(pid: int) -> str | None:
    if sys.platform == "darwin":
        try:
            return darwin_started(pid)
        except (OSError, AttributeError):
            pass
        reply = subprocess.run(
            ["/bin/ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True,
            text=True,
            env={"PATH": os.defpath, "LC_ALL": "C"},
            timeout=5,
        )
        return reply.stdout.strip() if reply.returncode == 0 else None
    try:
        # The comm field may contain spaces and parentheses.
        stat = Path(f"/proc/{pid}/stat").read_text()
        return stat.rsplit(")", 1)[1].split()[19]
    except FileNotFoundError:
        return None


def save(path: Path, value: dict[str, Any]) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value))
    temporary.replace(path)


def inside(root: Path, value: str) -> Path:
    candidate = root / value
    if Path(value).is_absolute() or ".." in Path(value).parts:
        raise ValueError("unsafe_remote_path")
    for parent in (candidate, *candidate.parents):
        if parent == root:
            break
        if parent.is_symlink():
            raise ValueError("unsafe_remote_path")
    candidate.resolve().relative_to(root.resolve())
    return candidate


def login_environment() -> dict[str, str]:
    """The person's own environment, as a terminal on his computer has it.

    A connected computer runs commands as its user in his project, like a
    command typed in his terminal: his PATH (Homebrew, toolchains), HOME, Git
    identity and credential helpers, ssh-agent and ~/.ssh/config for his own
    servers. The login shell prints it once; without one, the session's own.
    """
    import pwd

    shell = pwd.getpwuid(os.getuid()).pw_shell or "/bin/sh"
    env = dict(os.environ)
    try:
        reply = subprocess.run(
            [shell, "-lc", "env -0"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=15,
            cwd=os.path.expanduser("~"),
        )
        if reply.returncode == 0:
            found = {}
            for item in reply.stdout.split(b"\0"):
                key, _, value = item.decode("utf-8", errors="replace").partition("=")
                if key.isidentifier():
                    found[key] = value
            if found.get("PATH"):
                env = found
    except (OSError, subprocess.TimeoutExpired):
        pass
    # The desktop application's own commands come first: its `sudo` asks for the
    # password in a window of the computer, as there is no terminal here.
    if first := os.environ.get("ATLAS_PATH_FIRST"):
        env["PATH"] = first + os.pathsep + env.get("PATH", os.defpath)
    env.setdefault("LANG", "C.UTF-8")
    # Nobody can answer a prompt: Git and pagers must not wait for one.
    env.update(GIT_TERMINAL_PROMPT="0", GIT_EDITOR="true", GIT_PAGER="cat", PAGER="cat")
    env.pop("SHLVL", None)
    return env


def write(root: Path, data: dict[str, Any]) -> dict[str, Any]:
    """Write one file of the project, as an editor would; never inside .git."""
    target = inside(root, data["path"])
    relative = target.relative_to(root)
    if ".git" in relative.parts or not relative.parts:
        raise ValueError("unsafe_remote_path")
    content = base64.b64decode(data["content"], validate=True)
    if len(content) > MAX_FETCH:
        raise ValueError("remote_write_limit")
    created = not target.exists()
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise ValueError("unsafe_remote_path")
    target.parent.mkdir(parents=True, exist_ok=True)
    inside(root, str(target.relative_to(root)))
    temporary = target.with_name("." + target.name + ".atlas-tmp")
    temporary.write_bytes(content)
    if not created:
        temporary.chmod(target.stat().st_mode & 0o7777)
    temporary.replace(target)
    return dict(
        path=str(relative),
        size_bytes=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        created=created,
    )


def supervise(root: Path, state_dir: Path, data: dict[str, Any]) -> None:
    record = state_dir / "state.json"
    if data.get("in_place"):
        env = login_environment()
    else:
        env = {
            "PATH": "/usr/local/bin:" + os.defpath,
            "HOME": str(root),
            "LANG": "C.UTF-8",
        }
    if data.get("write"):
        started = time.time()
        try:
            written = write(root, data["write"])
        except (OSError, ValueError) as exc:
            save(
                record,
                dict(
                    state="failed",
                    exit_code=1,
                    error="remote_write_failed",
                    started_at=started,
                    ended_at=time.time(),
                ),
            )
            (state_dir / "output.log").write_text("write refused: " + str(exc) + "\n")
            return
        (state_dir / "output.log").write_text(
            "wrote {path} ({size_bytes} bytes, sha256 {sha256})\n".format(**written)
        )
        save(
            record,
            dict(
                state="succeeded", exit_code=0, started_at=started, ended_at=time.time()
            ),
        )
        return
    dot = inside(root, ".atlas/remote.env")
    if dot.is_file():
        if dot.stat().st_size > 65536:
            raise ValueError("remote_env_limit")
        for line in dot.read_text().splitlines():
            if not line.strip() or line.startswith("#"):
                continue
            key, value = line.split("=", 1)
            if not key.isidentifier() or key in {"LD_PRELOAD", "LD_LIBRARY_PATH"}:
                raise ValueError("invalid_remote_env")
            env[key] = value

    with (state_dir / "output.log").open("wb", buffering=0) as log:
        cwd = inside(root, data["cwd"])
        if not cwd.is_dir():
            save(
                record,
                dict(state="failed", exit_code=None, error="remote_cwd_unavailable"),
            )
            return
        child = subprocess.Popen(
            ["/bin/sh", "-c", data["command"]],
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        started = time.time()
        state = dict(
            state="running",
            pid=child.pid,
            started_at=started,
            exit_code=None,
            timeout_s=data["timeout_s"],
            process_start=process_identity(child.pid),
        )
        save(record, state)
        reason, received, eof, next_disk = "", 0, False, started + 1
        if child.stdout is None:
            raise ValueError("missing_output_pipe")
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ)
            while True:
                for _, _ in selector.select(0.05):
                    chunk = os.read(child.stdout.fileno(), 65536)
                    if not chunk:
                        eof = True
                        selector.unregister(child.stdout)
                        break
                    room = max(0, MAX_LOG - received)
                    log.write(chunk[:room])
                    received += len(chunk)
                    if received > MAX_LOG:
                        reason = "output_limit"
                if (state_dir / "cancel").exists():
                    reason = "cancelled"
                elif time.time() - started >= data["timeout_s"]:
                    reason = "timed_out"
                if not data.get("in_place") and time.time() >= next_disk:
                    begun = time.time()
                    if over(root, data["disk_quota_bytes"]):
                        reason = "disk_limit"
                    # Counting takes a tenth of the time at most.
                    next_disk = time.time() + max(1, 9 * (time.time() - begun))
                if reason or child.poll() is not None:
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                if child.poll() is not None and eof:
                    break
        code = child.wait()
        child.stdout.close()
        state.update(
            state=reason
            if reason in {"cancelled", "timed_out"}
            else "failed"
            if reason or code != 0
            else "succeeded",
            exit_code=code,
            ended_at=time.time(),
        )
        if reason in {"output_limit", "disk_limit"}:
            state["error"] = "runner_" + reason
        save(record, state)


def main(data: dict[str, Any]) -> dict[str, Any]:
    root = Path(os.path.expanduser(data["root"]))
    operation = data["operation"]
    # A connected computer keeps Atlas's command records in ~/.atlas, never in
    # the person's project or next to it.
    control = (
        Path(os.path.expanduser(data["control"]))
        if data.get("control")
        else root.parent / "control"
    )
    if operation == "reports":
        reports: list[dict[str, str]] = []
        size = 0
        for index, path in enumerate(root.rglob("*")):
            if index >= 20000 or len(reports) >= 3:
                break
            if not (
                path.name.endswith(".tap")
                or (
                    path.suffix == ".xml"
                    and ("junit" in path.name or "test" in path.name)
                )
            ):
                continue
            path = inside(root, str(path.relative_to(root)))
            if not path.is_file() or path.stat().st_size + size > 1048576:
                continue
            content = path.read_bytes()
            size += len(content)
            if size > 1048576:
                break
            reports.append(
                dict(name=path.name, content=base64.b64encode(content).decode())
            )
        return dict(reports=reports, bytes_received=size)
    if operation == "forget":
        # Only Atlas's own records of a session: the project is the person's.
        if control.resolve().is_relative_to(Path.home().resolve() / ".atlas" / "runs"):
            import shutil

            shutil.rmtree(control, ignore_errors=True)
        return dict(state="closed")
    if operation == "fetch":
        pattern = data["path_or_glob"]
        inside(root, pattern)
        files: list[dict[str, Any]] = []
        size = 0
        for name in glob.iglob(str(root / pattern), recursive=True):
            path = inside(root, str(Path(name).relative_to(root)))
            if not path.is_file() or ".git" in path.relative_to(root).parts:
                continue
            size += path.stat().st_size
            if size > MAX_FETCH or len(files) >= 20:
                raise ValueError("remote_fetch_limit")
            content = path.read_bytes()
            if len(content) + sum(f["size_bytes"] for f in files) > MAX_FETCH:
                raise ValueError("remote_fetch_limit")
            files.append(
                dict(
                    path=str(path.relative_to(root)),
                    content=base64.b64encode(content).decode(),
                    size_bytes=len(content),
                    sha256=hashlib.sha256(content).hexdigest(),
                )
            )
        return dict(files=files)
    state_dir = control / data["command_id"]
    if operation == "launch":
        # mkdir is the remote idempotency boundary. Existing intent is reconciled,
        # never launched a second time even after an ambiguous SSH disconnect.
        control.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            state_dir.mkdir(mode=0o700)
        except FileExistsError:
            return dict(state="unknown")
        save(state_dir / "state.json", dict(state="unknown", exit_code=None))
        pid = os.fork()
        if pid == 0:
            os.setsid()
            for descriptor in (0, 1, 2):
                fd = os.open(os.devnull, os.O_RDWR)
                os.dup2(fd, descriptor)
                if fd > 2:
                    os.close(fd)
            try:
                supervise(root, state_dir, data)
            except (OSError, ValueError):
                save(
                    state_dir / "state.json",
                    dict(
                        state="failed", exit_code=None, error="remote_supervisor_failed"
                    ),
                )
            os._exit(0)
        return dict(state="running")
    if operation == "cancel":
        (state_dir / "cancel").touch()
    state = json.loads((state_dir / "state.json").read_text())
    if state["state"] == "running":
        current_identity = process_identity(state["pid"])
        identity_matches = (
            current_identity is not None and current_identity == state["process_start"]
        )
        expired = time.time() - state["started_at"] >= state.get("timeout_s", 1800)
        if identity_matches and (operation == "cancel" or expired):
            try:
                os.killpg(state["pid"], signal.SIGKILL)
            except ProcessLookupError:
                pass
            state.update(
                state="cancelled" if operation == "cancel" else "timed_out",
                ended_at=time.time(),
                exit_code=-9,
            )
            save(state_dir / "state.json", state)
        if not identity_matches:
            state["state"] = "unknown"
    log = state_dir / "output.log"
    if log.exists():
        if operation == "log":
            with log.open("rb") as stream:
                content = stream.read(MAX_LOG + 65536)
            state["content"] = base64.b64encode(content).decode()
        else:
            with log.open("rb") as stream:
                stream.seek(max(0, log.stat().st_size - 4096))
                state["output"] = stream.read(4096).decode("utf-8", errors="replace")
        state["bytes_received"] = log.stat().st_size
    state.pop("process_start", None)
    state.pop("pid", None)
    return dict(state)


if __name__ == "__main__":
    try:
        print(json.dumps(main(json.loads(sys.stdin.read()))))
    except (OSError, ValueError, KeyError):
        print(json.dumps(dict(error="remote_operation_failed", state="unknown")))
        sys.exit(1)
