"""Render check of a side-panel app: Atlas opens it before saying it is done.

The static checks (packages/artifact_html.py) parse the file; they cannot see
a page that throws when it loads, stays blank, or needs what the preview
blocks. This check opens the file in headless Chromium with the side view's
headers (artifact_routes.PREVIEW_CSP, the storage shim), waits for it to
settle, presses up to three visible buttons and reports, as problems:

- an uncaught error or rejected promise, at load or after a press;
- a Content Security Policy violation (a request the preview blocks);
- a blank page: no visible text, control, drawing or painted box;
- buttons on the page and no event handler anywhere (nothing can react);
- a page that does not finish loading or stops responding;
- an uncaught error once its timers have run LATER_MS on the page's clock
  with nobody touching it (a countdown that ends, a sound at the end of a
  question);
- an <img> without a source, or whose source does not load, shown or hidden
  (the side view draws a broken picture as soon as it is displayed);
- a sound started before the person's first press or key (an AudioContext
  created, or a media element played, without a gesture): the browser keeps
  it silent ("The AudioContext was not allowed to start").

The last two are defects the repair must fix, but a page that still has one
after the repair works otherwise: it is delivered and the answer says what
does not (SOFT_CODES, soft_note).

Runtime (docs/27-app-render-check.md): one throwaway container per check from
the atlas-app-render image (infra/docker/Dockerfile.app-render), without
network, read-only, as a non-root user, memory and process capped, killed at
CHECK_SECONDS. ATLAS_APP_RENDER selects it: "docker" on hosted instances,
"local" (the host's Playwright, development and tests), "off" (the default:
static checks only). When the runtime cannot run, the check says so
("unavailable") and the turn keeps its static checks: a missing browser never
fails an app.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import signal
import sys
import time
import uuid
from datetime import datetime, timezone
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

log = logging.getLogger(__name__)

# The check script, services/orchestrator/app_render_worker.py: passed as
# source to the container (or the host interpreter), never imported.
WORKER = Path(__file__).with_name("app_render_worker.py")
DEFAULT_IMAGE = "atlas-app-render:local"
# Whole check, browser start included (measured on the build VM: 2.2 to 2.8 s
# for a container, 1.3 to 1.8 s on the host).
CHECK_SECONDS = 15.0
# More time for the expectations ledger's checks (each interaction on a page
# of its own, ASSERT_BUDGET_MS in all).
ASSERT_SECONDS = 7.0
ASSERT_BUDGET_MS = 6000
# A check that cannot have this much time is not started.
MINIMUM_SECONDS = 6.0
# The container's own hard limit: the longest check, plus a margin for the
# browser's start and the worker's final report.
CONTAINER_SECONDS = CHECK_SECONDS + ASSERT_SECONDS + MINIMUM_SECONDS
# use(): the agent's own steps on the page (use_app), at most USE_STEPS, all
# within USE_SECONDS (browser start included).
USE_SECONDS = 25.0
# Someone who plays a rhythm, records and exports needs more than one action's time:
# cut at 25 s, they reported that the page had frozen (2026-12-31).
USE_LONG_SECONDS = 70.0
USE_STEPS = 30
# The longest line the worker may write (its final report, one line of JSON):
# the state after each of USE_STEPS steps, each with the page's text, fields
# and stored data. The stream's default (64 KiB) is passed by a long page
# written in a script that JSON escapes, operated in many steps.
REPORT_BYTES = 8 * 1024 * 1024
USE_CONTAINER_SECONDS = USE_SECONDS + MINIMUM_SECONDS
# A container older than this is an orphan, whichever kind of run started it.
REAP_AFTER_SECONDS = max(CONTAINER_SECONDS, USE_LONG_SECONDS + MINIMUM_SECONDS)
LOAD_MS = 6000
SETTLE_MS = 800
CLICKS = 3
# Page-clock time run forward after the load, within LATER_BUDGET_MS of real
# time (an interval-driven page runs 30 s in about 0.1 s).
LATER_MS = 30000
LATER_BUDGET_MS = 2500
MEMORY = "512m"
PIDS = "256"
MAX_PROBLEMS = 6
# Reports kept in the process: a file is opened once (a repair that writes the
# same bytes again, the stored version a follow-up starts from).
REMEMBERED = 64
MAX_DETAIL = 160

Status = Literal["ok", "problems", "unavailable", "skipped"]

# Problems a repair can fix in the file, in the order they are reported.
CODES = (
    "not_loaded",
    "not_responding",
    "page_error",
    "later_error",
    "control_error",
    "csp_violation",
    "blocked_request",
    "blank_page",
    "dead_controls",
    "broken_image",
    "audio_without_gesture",
)
NETWORK_CODES = frozenset({"csp_violation", "blocked_request"})
# Defects of a page that otherwise works: repaired once, then said.
SOFT_CODES = frozenset({"broken_image", "audio_without_gesture"})


@dataclass(frozen=True)
class RenderProblem:
    code: str
    detail: str = ""


@dataclass
class RenderReport:
    status: Status
    problems: list[RenderProblem] = field(default_factory=list)
    ms: float = 0.0
    reason: str = ""
    # The expectations ledger's checks (expectations.py), by requirement id,
    # and the page's main colours; empty when none were asked.
    assertions: dict[str, dict[str, Any]] = field(default_factory=dict)
    palette: list[str] = field(default_factory=list)

    @property
    def codes(self) -> list[str]:
        return sorted({problem.code for problem in self.problems}, key=CODES.index)


def mode() -> str:
    value = os.environ.get("ATLAS_APP_RENDER", "off").strip().lower()
    return value if value in {"off", "docker", "local"} else "off"


def image() -> str:
    return os.environ.get("ATLAS_APP_RENDER_IMAGE", "").strip() or DEFAULT_IMAGE


_semaphore: asyncio.Semaphore | None = None


def _gate() -> asyncio.Semaphore:
    """At most ATLAS_APP_RENDER_CONCURRENCY browsers per process (default 2)."""
    global _semaphore
    if _semaphore is None:
        try:
            size = int(os.environ.get("ATLAS_APP_RENDER_CONCURRENCY", "2"))
        except ValueError:
            size = 2
        _semaphore = asyncio.Semaphore(max(1, min(size, 8)))
    return _semaphore


def settings(
    assertions: list[dict[str, Any]] | None = None, palette: bool = False
) -> dict[str, object]:
    from services.orchestrator.artifact_routes import PREVIEW_CSP, PREVIEW_HEADERS

    return {
        "assertions": list(assertions or []),
        "assert_budget_ms": ASSERT_BUDGET_MS,
        "palette": palette,
        # The side view's policy; frame-ancestors does not apply to a page
        # opened at the top level.
        "csp": PREVIEW_CSP + "'none'",
        "permissions": PREVIEW_HEADERS["Permissions-Policy"],
        "load_ms": LOAD_MS,
        "settle_ms": SETTLE_MS,
        "clicks": CLICKS,
        "later_ms": LATER_MS,
        "later_budget_ms": LATER_BUDGET_MS,
    }


def served(document: str) -> bytes:
    """The bytes the side view serves for this file (with its storage shim)."""
    from services.orchestrator.artifact_routes import preview_body

    return preview_body(document.encode("utf-8"))


def _command(
    name: str, source: str, config: str, limit: float = CONTAINER_SECONDS
) -> list[str]:
    if mode() == "local":
        return [sys.executable, "-I", "-c", source, config]
    return [
        "docker",
        "run",
        "--rm",
        "-i",
        "--pull",
        "never",
        "--name",
        name,
        "--label",
        "atlas.purpose=app-render",
        "--network",
        "none",
        "--memory",
        MEMORY,
        "--memory-swap",
        MEMORY,
        "--pids-limit",
        PIDS,
        "--cpus",
        "1",
        "--read-only",
        "--tmpfs",
        "/tmp:size=64m",
        "--tmpfs",
        "/home/render:size=16m",
        "--shm-size",
        "64m",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        image(),
        "timeout",
        "-s",
        "KILL",
        str(int(limit)),
        "python",
        "-I",
        "-c",
        source,
        config,
    ]


async def _remove(name: str) -> None:
    try:
        process = await asyncio.create_subprocess_exec(
            "docker",
            "rm",
            "-f",
            "-v",
            name,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(process.wait(), 10)
    except (OSError, TimeoutError):
        log.warning("app_render_cleanup_failed name=%s", name)


async def reap_orphans() -> None:
    """Remove every orphaned render container, and only those."""
    try:
        process = await asyncio.create_subprocess_exec(
            "docker",
            "ps",
            "--filter",
            "label=atlas.purpose=app-render",
            "--format",
            "{{.ID}} {{.CreatedAt}}",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), 10)
        except TimeoutError:
            process.kill()
            await process.wait()
            return
        if process.returncode != 0:
            return
        for line in stdout.decode("utf-8", "replace").splitlines():
            identifier, _, created = line.partition(" ")
            if not identifier:
                continue
            # Docker prints "2026-11-27 10:09:17 +0000 UTC": the zone name
            # after the offset is not parsed.
            try:
                created_at = datetime.strptime(
                    " ".join(created.split()[:3]), "%Y-%m-%d %H:%M:%S %z"
                )
            except ValueError:
                continue
            age = (datetime.now(timezone.utc) - created_at).total_seconds()
            if age <= REAP_AFTER_SECONDS:
                continue
            log.warning("app_render_orphan_removed name=%s age=%s", identifier, age)
            await _remove(identifier)
    except OSError:
        log.warning("app_render_reaper_unavailable")


REAP_SECONDS = 300.0


async def reap_periodically() -> None:
    while True:
        await reap_orphans()
        await asyncio.sleep(REAP_SECONDS)


async def _run(
    document: bytes,
    seconds: float,
    config: dict[str, object] | None = None,
    limit: float = CONTAINER_SECONDS,
) -> tuple[list[str], dict[str, Any] | None]:
    """The stages seen and the worker's result (None when it gave none)."""
    name = "atlas-app-render-" + uuid.uuid4().hex[:12]
    command = _command(
        name,
        WORKER.read_text(encoding="utf-8"),
        json.dumps(config if config is not None else settings()),
        limit,
    )
    local = mode() == "local"
    process = await asyncio.create_subprocess_exec(
        *command,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=local,
        limit=REPORT_BYTES,
    )
    stages: list[str] = []
    result: dict[str, Any] | None = None

    async def talk() -> None:
        nonlocal result
        assert process.stdin is not None and process.stdout is not None
        process.stdin.write(document)
        await process.stdin.drain()
        process.stdin.close()
        while line := await process.stdout.readline():
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict) and isinstance(message.get("stage"), str):
                stages.append(message["stage"])
            elif isinstance(message, dict) and isinstance(message.get("result"), dict):
                result = message["result"]
        await process.wait()

    try:
        await asyncio.wait_for(talk(), seconds)
    except (TimeoutError, BrokenPipeError, ConnectionResetError):
        if local:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.wait()
    finally:
        if not local:
            await _remove(name)
    return stages, result


_reports: OrderedDict[str, RenderReport] = OrderedDict()
_versions: OrderedDict[tuple[str, int], RenderReport] = OrderedDict()


def _keep(
    store: OrderedDict[Any, RenderReport], key: Any, report: RenderReport
) -> None:
    store[key] = report
    store.move_to_end(key)
    while len(store) > REMEMBERED:
        store.popitem(last=False)


def _key(body: bytes, config: dict[str, object]) -> str:
    """The served bytes, the check's settings (the ledger's assertions
    included) and the worker: the same three give the same report."""
    return hashlib.sha256(
        body + json.dumps(config, sort_keys=True).encode() + WORKER.read_bytes()
    ).hexdigest()


def forget() -> None:
    """Drop every remembered report (tests)."""
    _reports.clear()
    _versions.clear()


def remember_version(artifact_id: str, version: int, report: RenderReport) -> None:
    """The report of a stored version, for the follow-up that changes it."""
    if report.status in {"ok", "problems"}:
        _keep(_versions, (artifact_id, version), report)


def version_report(artifact_id: str, version: int) -> RenderReport | None:
    """The report of a stored version checked in this process, if any."""
    report = _versions.get((artifact_id, version))
    return replace(report, ms=0.0, reason="remembered") if report else None


async def check(
    document: str,
    seconds: float = CHECK_SECONDS,
    *,
    assertions: list[dict[str, Any]] | None = None,
    palette: bool = False,
) -> RenderReport:
    """Open the app as the side view would and report what does not work.

    assertions and palette: the expectations ledger's checks of this version
    (expectations.assertions), run in the same browser.

    A file already opened in this process with the same checks (the same
    served bytes and settings) is not opened again: its report is returned
    with reason "remembered".
    """
    if mode() == "off":
        return RenderReport("skipped", reason="off")
    body = served(document)
    config = settings(assertions, palette)
    key = _key(body, config)
    if key in _reports:
        _reports.move_to_end(key)
        return replace(_reports[key], ms=0.0, reason="remembered")
    seconds = min(seconds, CHECK_SECONDS + (ASSERT_SECONDS if assertions else 0.0))
    if seconds < MINIMUM_SECONDS:
        return RenderReport("skipped", reason="deadline")
    started = time.monotonic()
    try:
        async with asyncio.timeout(seconds):
            await _gate().acquire()
    except TimeoutError:
        return RenderReport("unavailable", reason="busy", ms=_ms(started))
    try:
        left = seconds - (time.monotonic() - started)
        stages, result = await _run(body, left, config)
    except (OSError, asyncio.CancelledError) as error:
        log.warning("app_render_unavailable error=%s", type(error).__name__)
        if isinstance(error, asyncio.CancelledError):
            raise
        return RenderReport("unavailable", reason="runtime", ms=_ms(started))
    finally:
        _gate().release()
    if result is None:
        if "loaded" in stages:
            # The page loaded, then never let the check finish: an endless loop.
            report = RenderReport(
                "problems", [RenderProblem("not_responding")], _ms(started)
            )
        else:
            log.warning("app_render_unavailable stages=%s", ",".join(stages) or "-")
            return RenderReport("unavailable", reason="runtime", ms=_ms(started))
    else:
        found = problems(result)
        report = RenderReport("problems" if found else "ok", found, _ms(started))
        for entry in result.get("assertions") or []:
            if isinstance(entry, dict) and isinstance(entry.get("id"), str):
                report.assertions[entry["id"]] = entry
        report.palette = [
            str(colour)
            for colour in result.get("palette") or []
            if isinstance(colour, str)
        ][:6]
    _keep(_reports, key, report)
    log.info(
        "app_render status=%s codes=%s ms=%d",
        report.status,
        ",".join(report.codes) or "-",
        report.ms,
    )
    return report


def use_settings(
    steps: list[dict[str, Any]],
    read: list[str],
    step_text: int | None = None,
    longest: float = USE_SECONDS,
) -> dict[str, object]:
    """The worker's settings for use(): the agent's steps and what to report.
    step_text, when given, is how much of the page's visible text the worker
    reports after each step (its own bound otherwise, and never more than it
    reports of the last state)."""
    return {
        "use": {
            "steps": list(steps)[:USE_STEPS],
            "read": list(read),
            # Steps stop here; the browser start and the final report fit in
            # the rest of the longest use.
            "budget_ms": int((longest - MINIMUM_SECONDS) * 1000),
            **({"step_text": int(step_text)} if step_text else {}),
        },
        "load_ms": LOAD_MS,
    }


async def use(
    document: bytes,
    steps: list[dict[str, Any]],
    read: list[str],
    seconds: float = USE_SECONDS,
    step_text: int | None = None,
    beside: Mapping[str, bytes] | None = None,
    longest: float = USE_SECONDS,
) -> dict[str, Any]:
    """Use the page as the person will: open the file itself (not the side
    view's sandboxed copy, so storage is real and survives a reload), run the
    agent's steps (click, set, key, reload, wait) and return the state after
    each, with page errors, blocked requests and dialogs. Same container and
    isolation as check(); never remembered, each call is a fresh browser.
    step_text: how much visible text to report after each step, for a caller
    that compares the steps (use_settings).
    beside: the other files of the app, by their path from the page's folder; the
    page loads them as it will for the person. Without them an app made of several
    files opened with no script and no style (2026-12-31).
    longest: how long the steps may take in all, for a session longer than one
    action of a writer (USE_LONG_SECONDS)."""
    if mode() == "off":
        return {"error": "app_runtime_unavailable", "reason": "off"}
    seconds = min(seconds, longest)
    if seconds < MINIMUM_SECONDS:
        return {"error": "app_runtime_unavailable", "reason": "deadline"}
    started = time.monotonic()
    try:
        async with asyncio.timeout(seconds):
            await _gate().acquire()
    except TimeoutError:
        return {"error": "app_runtime_unavailable", "reason": "busy"}
    try:
        left = seconds - (time.monotonic() - started)
        files = dict(beside or {})
        stages, result = await _run(
            document + b"".join(files.values()),
            left,
            dict(
                use_settings(steps, read, step_text, seconds),
                files=[[name, len(content)] for name, content in files.items()],
            ),
            int(USE_CONTAINER_SECONDS + longest - USE_SECONDS),
        )
    except OSError as error:
        log.warning("app_use_unavailable error=%s", type(error).__name__)
        return {"error": "app_runtime_unavailable", "reason": "runtime"}
    finally:
        _gate().release()
    if result is None:
        if "loaded" in stages:
            # The page loaded, then a step never returned (an endless loop).
            return {
                "error": "app_not_responding",
                "ms": int(_ms(started)),
                "limit_seconds": seconds,
            }
        log.warning("app_use_unavailable stages=%s", ",".join(stages) or "-")
        return {"error": "app_runtime_unavailable", "reason": "runtime"}
    log.info("app_use steps=%d ms=%d", len(steps), _ms(started))
    return result


def _ms(started: float) -> float:
    return (time.monotonic() - started) * 1000


def _text(value: object) -> str:
    return " ".join(str(value or "").split())[:MAX_DETAIL]


def problems(result: dict[str, Any]) -> list[RenderProblem]:
    """The problems of one worker result, most serious first, deduplicated."""
    found: list[RenderProblem] = []
    for error in result.get("errors") or []:
        if not isinstance(error, dict):
            continue
        message = _text(error.get("message"))
        if message.startswith("not_loaded"):
            found.append(RenderProblem("not_loaded"))
        elif error.get("phase") == "click":
            control = _text(error.get("control"))[:40]
            found.append(RenderProblem("control_error", f"{control}␟{message}"))
        elif error.get("phase") == "later":
            found.append(RenderProblem("later_error", message))
        else:
            found.append(RenderProblem("page_error", message))
    for violation in result.get("violations") or []:
        if isinstance(violation, dict):
            found.append(
                RenderProblem(
                    "csp_violation",
                    f"{_text(violation.get('directive'))}␟"
                    f"{_text(violation.get('uri'))}",
                )
            )
    if not any(problem.code == "csp_violation" for problem in found):
        for text in result.get("refused") or []:
            found.append(RenderProblem("csp_violation", "␟" + _text(text)))
    for url in result.get("blocked") or []:
        found.append(RenderProblem("blocked_request", _text(url)))
    if result.get("loaded") and not result.get("visible"):
        found.append(RenderProblem("blank_page"))
    if result.get("loaded") and int(result.get("buttons") or 0) > 0:
        if not result.get("handlers"):
            found.append(RenderProblem("dead_controls"))
    for image in result.get("images") or []:
        if not isinstance(image, dict):
            continue
        reason = "empty" if image.get("reason") == "empty" else "unloadable"
        found.append(
            RenderProblem(
                "broken_image",
                f"{_text(image.get('name'))[:60]}␟{reason}␟"
                f"{_text(image.get('src'))[:60]}",
            )
        )
    for started in result.get("audio") or []:
        found.append(RenderProblem("audio_without_gesture", _text(started)[:40]))
    unique: list[RenderProblem] = []
    for problem in found:
        if problem not in unique:
            unique.append(problem)
    unique.sort(key=lambda problem: CODES.index(problem.code))
    return unique[:MAX_PROBLEMS]


# What the model reads to repair the file.
REPAIR_LINES = {
    "not_loaded": "the page did not finish loading within 6 seconds (an endless loop "
    "or blocking code when it loads)",
    "not_responding": "the page stopped responding after it loaded (an endless loop)",
    "page_error": "uncaught error when the page loads: {0}",
    "later_error": "uncaught error once the page has been left alone for a while "
    "(a timer or an animation ran): {0}",
    "control_error": 'pressing the button "{0}" throws: {1}',
    "csp_violation": "blocked by the preview's security policy ({0}): {1}",
    "blocked_request": "the page tried to open another address: {0}",
    "blank_page": "the page shows nothing: no visible text, control or drawing "
    "after it loads",
    "dead_controls": "the page shows buttons but no event handler is attached "
    "anywhere, so nothing reacts",
    "broken_image": "the image {0} {1} (shown or hidden, it is a broken picture "
    "in the preview): give every <img> a source that loads (an embedded data: "
    "URI or an atlas-media reference), or create or keep the element only while "
    "there is a picture to show",
    "audio_without_gesture": "sound is started before the user's first click or "
    "key ({0}), so the browser keeps it silent: create the AudioContext (or call "
    "resume()) and start media only inside a click, touch or key handler, never "
    "when the page loads or from a timer before the first press",
}
IMAGE_REASONS = {
    "empty": "has no source",
    "unloadable": "has a source that does not load ({0})",
}


def repair_lines(report: RenderReport) -> str:
    lines = []
    for problem in report.problems:
        parts = problem.detail.split("␟") if problem.detail else []
        if problem.code == "broken_image":
            name, reason, src = (parts + ["", "", ""])[:3]
            parts = [
                name,
                IMAGE_REASONS.get(reason, IMAGE_REASONS["empty"]).format(src),
            ]
        lines.append("- " + REPAIR_LINES[problem.code].format(*parts, "", ""))
    return "\n".join(lines)


def hard(report: RenderReport) -> bool:
    """Whether the report has a problem that keeps the page from working."""
    return any(problem.code not in SOFT_CODES for problem in report.problems)
