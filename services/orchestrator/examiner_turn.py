"""The examiner in a Work turn: shadow mode (lot 1).

ATLAS_EXAMINER=shadow runs the examiner (examiner.py) on every Work turn and
records its result; nothing the person receives changes: no refusal, no note,
no status, no step shown. Unset or "off" (the default), nothing runs.
ATLAS_EXAMINER=govern makes its evidence decide the turn (examiner_govern.py,
lot 2); this module keeps what both modes share and the one predicate the
existing check layers read to stand aside (governs).

- At the start of the turn, while the workspace is prepared, the exam is
  written from the person's own messages (start: a task of its own, raised to
  the project's privacy level before its first call).
- The files the person provided to the work are the session's base files
  (the project files the Work session was given, each at the version the
  turn started from). Their names are read while the exam is prepared
  (Examination._provided) and told to the exam writer; their text is read
  from the project's store when a judgement is about to run
  (Examination.material: a few files, those the person's messages name
  first, each bounded, within MATERIAL_SECONDS) and shown to the judge
  as given data, never as a deliverable. It follows the
  privacy level as the delivered files do: it travels only in the calls
  that carry them, and nothing is read for a turn limited to owned servers.
- When the work has ended and its files are saved, the delivered files are
  described while the workspace still exists (Examination.observe), within
  ATLAS_EXAMINER_OBSERVE_SECONDS and never beyond the turn's own time. This
  is the only time the examiner adds before the answer.
- The judgement runs after the turn, in a task that outlives the request (the
  pattern of session_updates.schedule: a named task held in a module set
  until done), with its own deadline. A failed or
  stopped turn is examined too: nothing delivered is a result. A turn the
  person cancelled is not.
- The result goes to the examiner's store (examiner_store.py) and one
  "examiner" event with counts only goes to the journal.

Independence: the exam writer and the judge use a profile of another model
family than the turn's own profile; the audit of the exam uses a third family
when one exists. The two profiles are declared in the gateway's routing (roles
"examiner" and "examiner_second" of picture_roles in
services/model-gateway/routing.yaml)
and an instance may name others (ATLAS_EXAMINER_PROFILE,
ATLAS_EXAMINER_SECOND_PROFILE). A turn limited to owned servers (Strict, or Enhanced
without the pseudonymiser) has one model only: no call is made, nothing is
proven. Calls are single attempts on the profile's own model: a fallback to
another role's model would undo the independence.

Costs: each call's budget follows the size it reads, within the gateway's
maximum for its kind of call. What the exam cost by the end of the turn is
added to the turn's spend like the other checks; what the judgement costs
after the turn is in the event and the stored result only (the turn's
account is closed by then).

Instruments: the Work container's office engine (code_worker.recalculate,
use_file), the preview renderer (deliverable_render.render_pages), the app
render container (app_render.use), the vision role of the gateway. After the
turn its workspace is gone: a what-if then runs in a workspace of the
examiner's own, without network, created when first needed and erased with
the judgement.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from decimal import ROUND_CEILING, Decimal
import hashlib
import io
import itertools
import json
import logging
import os
from pathlib import Path, PurePosixPath
import tarfile
import time
from typing import Any
from uuid import uuid4

from packages import privacy
from services.orchestrator import examiner, examiner_store
from services.orchestrator.examiner import (
    AS_IT_IS,
    REFUSED,
    Delivered,
    Exam,
    FailedCall,
    FileObservation,
    Material,
    Observation,
    Pages,
    Reply,
    Result,
    Role,
    TestRun,
    Unavailable,
    Usage,
)

log = logging.getLogger(__name__)

# The description of the delivered files, before the answer: bounded.
OBSERVE_SECONDS = 20.0
# Kept of the turn's own time when the observation starts.
TURN_MARGIN_SECONDS = 8.0
# The judgement after the turn, its wait for a free place included.
JUDGEMENT_SECONDS = 900.0
EXAM_WAIT_SECONDS = 240.0
JUDGEMENTS = 2
# The longest one call still receiving output may run (GatewayCaller.bound).
PROGRESS_SECONDS = 300.0
# The area of a turn's workspace the harness owns (use_evidence.HARNESS_AREA):
# nothing there is saved as a file of the turn.
OWN_FOLDER = "examiner"
# Delivered bytes kept for the examination, per turn.
KEPT_BYTES = 64 * 1024 * 1024
PAGE_SECONDS = 60.0
LOOK_PAGES = 12
TEST_SECONDS = 60.0
# A call's budget: its input at one token per byte (the gateway's reservation)
# and its output room, at rates above every profile's prices
# (source_faithfulness.BUDGET_EUR_PER_BYTE), within the gateway's maximum: 0.10
# EUR for a call that reads the person's messages, 0.30 EUR for one that reads
# files (contracts/m21-profiles.json).
BUDGET_EUR_PER_BYTE = Decimal("0.000002")
BUDGET_EUR_PER_OUTPUT_TOKEN = Decimal("0.000006")
BUDGET_MAX_EUR = Decimal("0.10")
BUDGET_FILES_MAX_EUR = Decimal("0.30")
STANDING_FILES = 12
COPY_FAILED = "ATLAS_EXAMINER_COPY_FAILED"
# What a command left in the background ends with it: a server still open held the
# answer back until the time limit, at each run.
ENDS_WITH_IT = "trap 'code=$?; trap \"\" TERM; kill 0; exit $code' EXIT"
# The files the person provided (the session's base files): how many are
# looked up by name, how long that may take, how many requests at a time; and
# for the few whose text the judge is shown, the bytes read of each and the
# time their reading may take in all.
PROVIDED_LISTED = 40
PROVIDED_SECONDS = 10.0
PROVIDED_REQUESTS = 4
MATERIAL_BYTES = 8 * 1024 * 1024
MATERIAL_SECONDS = 20.0

Complete = Callable[[dict[str, Any], float], Awaitable[dict[str, Any]]]

tasks: set[asyncio.Task[None]] = set()


MODES = ("shadow", "govern")
# The step a governed turn leaves in its interaction record (counts and codes).
STEP = "examiner"


def mode() -> str:
    """ "shadow", "govern" or "off" (ATLAS_EXAMINER; anything else is off). A
    measurement account may set it for one request (experiments.py)."""
    from services.orchestrator import experiments

    value = experiments.switch(
        "ATLAS_EXAMINER", os.environ.get("ATLAS_EXAMINER", "off")
    )
    value = value.strip().lower()
    return value if value in MODES else "off"


# The examination that governs the current Work turn (examiner_govern.py), if any.
governing: ContextVar[Any] = ContextVar("atlas_examiner_governing", default=None)


def governs(answered: Any = None) -> bool:
    """Whether the examiner's evidence decides: the Work turn running in this
    context, or the turn that answered an interaction (its record, once the
    turn is over). The one predicate every existing check layer reads to
    stand aside in govern mode. False while the examiner cannot judge (no
    independent model at this privacy level, a turn without a delivered
    file): the layers then work as before."""
    steps = getattr(answered, "steps", None)
    if isinstance(steps, list) and any(
        isinstance(step, dict)
        and step.get("phase") == STEP
        and step.get("decides") is True
        for step in steps
    ):
        return True
    examination = governing.get()
    return examination is not None and bool(examination.rules)


def observe_seconds() -> float:
    try:
        value = float(os.environ.get("ATLAS_EXAMINER_OBSERVE_SECONDS", ""))
    except ValueError:
        return OBSERVE_SECONDS
    return value if 0 <= value <= 120 else OBSERVE_SECONDS


def safe_code(text: object, fallback: str) -> str:
    """A cause as it may enter the journal: a lower-case code with an
    underscore (the instruments' own codes), else the fallback. Anything else
    could be content of a file."""
    value = str(text or "").strip()
    plain = value.replace("_", "")
    if (
        "_" in value
        and len(value) <= 40
        and plain.isascii()
        and plain.isalpha()
        and plain.islower()
    ):
        return value
    return fallback


# ---- independence ---------------------------------------------------------------


def profile_model(profile: str) -> str | None:
    """The provider model a profile reaches here (routing.yaml, with the
    environment's overrides), or None for a profile not served here."""
    import yaml

    from packages.profiles import PROFILES, enabled_hidden_profiles

    path = Path(__file__).resolve().parents[1] / "model-gateway" / "routing.yaml"
    routing = yaml.safe_load(path.read_text())
    try:
        if profile in enabled_hidden_profiles():
            entry = routing["hidden_roles"][routing["hidden_profiles"][profile]]
        elif profile not in PROFILES:
            return None
        elif provider := os.environ.get("ATLAS_PROVIDER"):
            # A provider preset answers every public profile with one model.
            return "provider:" + provider
        else:
            entry = routing["serverless"][routing["public_profiles"][profile]]
        return str(os.environ.get(entry["env"], entry["model"]))
    except (KeyError, TypeError, ValueError):
        return None


def family(model: str) -> str:
    """A model's family: the leading letters of its identifier, its
    publisher's prefix left out (two sizes or versions of one model line are
    one family)."""
    name = model.rsplit("/", 1)[-1].lower()
    return "".join(itertools.takewhile(str.isalpha, name)) or name


def declared(role: str) -> str:
    """The profile the routing declares for a role of the examiner ("" when
    it is not served here)."""
    from packages.profiles import picture_profile

    try:
        return picture_profile(role) or ""
    except (OSError, ValueError):
        return ""


def independent_profiles(writer: str | None) -> tuple[str | None, str | None]:
    """The judge's profile and the auditor's: the judge's is of another
    family than the writer's; the auditor's of a third family when one
    is served here, else the judge's own. (None, None) when no profile of
    another family than the writer's exists."""
    from packages.profiles import PROFILES, accepted_profile, enabled_hidden_profiles

    try:
        served = [*PROFILES, *enabled_hidden_profiles()]
    except ValueError:
        served = list(PROFILES)
    families: dict[str, str] = {}
    for name in served:
        model = profile_model(name)
        if model is not None:
            families[name] = family(model)
    written_by = families.get(writer or "")
    if written_by is None and writer:
        resolved = profile_model(writer)
        written_by = family(resolved) if resolved else None

    def first(preferred: str, excluded: set[str | None]) -> str | None:
        for name in dict.fromkeys([preferred, *served]):
            if (
                name in families
                and accepted_profile(name)
                and families[name] not in excluded
            ):
                return name
        return None

    judge = first(
        os.environ.get("ATLAS_EXAMINER_PROFILE", "").strip() or declared("examiner"),
        {written_by},
    )
    if judge is None:
        return None, None
    second = first(
        os.environ.get("ATLAS_EXAMINER_SECOND_PROFILE", "").strip()
        or declared("examiner_second"),
        {written_by, families[judge]},
    )
    return judge, second or judge


# ---- the model, through the gateway ----------------------------------------------


async def _complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
    from packages.ports import atlas_ports
    from services.orchestrator.model import GatewayModel

    return await GatewayModel.post(
        os.environ.get("ATLAS_GATEWAY_URL", atlas_ports().url("gateway")).rstrip("/")
        + "/agent/complete",
        payload,
        seconds,
    )


def budget(messages: list[dict[str, Any]], max_tokens: int, reads_files: bool) -> str:
    """The cost budget of one call, from the size it reads and may write."""
    size = len(json.dumps(messages, ensure_ascii=False).encode())
    need = size * BUDGET_EUR_PER_BYTE + max_tokens * BUDGET_EUR_PER_OUTPUT_TOKEN
    ceiling = BUDGET_FILES_MAX_EUR if reads_files else BUDGET_MAX_EUR
    return str(min(ceiling, need).quantize(Decimal("0.0001"), rounding=ROUND_CEILING))


class GatewayCaller:
    """examiner.ModelCaller on the product's gateway (JSON calls of open
    models, as deliverable_check and expectations make them)."""

    def __init__(self, writer: str | None, complete: Complete | None = None) -> None:
        self.writer = writer
        self.judge_profile, self.second_profile = independent_profiles(writer)
        self.call = complete or _complete
        # The end of the examination in progress (monotonic), when one is: a
        # call still receiving output may run until then (bound).
        self.until: float | None = None

    def bound(self, seconds: float) -> float:
        """The longest a call given seconds may run. A judge that is still
        writing under a busy provider is not cut at its 120 s: the gateway
        keeps a call that still receives output up to progress_timeout, and
        cuts one that went silent (its stall watch). Without an examination
        in progress, a call runs no longer than seconds."""
        from packages.profiles import chat_seconds

        limit = min(seconds, chat_seconds(False))
        if self.until is None:
            return limit
        return max(limit, min(self.until - time.monotonic(), PROGRESS_SECONDS))

    async def complete(
        self,
        role: Role,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int,
        seconds: float,
        whole: bool = False,
    ) -> Reply:
        """whole: the answer without the model's own reasoning, after one that
        reached its output limit (examiner.OutputCut)."""
        from packages.limits import output_cut
        from packages.profiles import chat_seconds
        from services.orchestrator.model import GatewayError

        if privacy.owned_only():
            # Owned servers answer every profile with one model: no independent
            # reader exists, and no content leaves for a shared provider.
            raise Unavailable("privacy_level")
        profile = self.second_profile if role == "audit" else self.judge_profile
        if profile is None:
            raise Unavailable("no_independent_profile")
        reads_files = role != "exam" and role != "audit"
        limit = min(seconds, chat_seconds(False))
        longest = self.bound(seconds)
        payload: dict[str, Any] = {
            "messages": messages,
            "tools": [],
            "profile": profile,
            "max_tokens": max_tokens,
            "timeout": round(max(1.0, limit), 1),
            "budget_eur": budget(messages, max_tokens, reads_files),
            "sampling_temperature": 0.0,
            "single_attempt": True,
            "local_enabled": False,
        }
        if role != "look":
            payload["response_format"] = {"type": "json_object"}
        if reads_files:
            payload["has_attachments"] = True
        if longest > limit + 1:
            payload["progress_timeout"] = round(longest, 1)
        # The audit compares a short draft with the person's words. With its own
        # reasoning the previous reader took 59 s, reached the output limit on half of the
        # drafts and corrected no more than without it (2 s, 2026-12-31).
        if whole or role == "audit":
            payload["reasoning_disabled"] = True
        try:
            reply = await self.call(payload, max(limit, longest) + 5)
        except GatewayError as error:
            if output_cut(error.detail):
                raise examiner.OutputCut(
                    error.measurements.get("reserved_eur")
                ) from None
            raise
        return Reply(
            str(reply.get("text") or ""), examiner.cost_of(reply.get("cost_eur"))
        )


# The examined files a page is opened with, at most.
NEAR_BYTES = 8 * 1024 * 1024


# ---- the instruments -------------------------------------------------------------


def packed(files: Mapping[str, bytes]) -> bytes:
    """The files under their own names, as one archive. A start script keeps the
    right to be run: the person gives it on their own computer."""
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as tar:
        for name, content in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            entry.mode = 0o755 if content.startswith(b"#!") else 0o644
            tar.addfile(entry, io.BytesIO(content))
    return archive.getvalue()


class ProductInstruments:
    """examiner.Instruments on the product's own instruments.

    workspace is the turn's while it exists (recalculation, tests); after the
    turn, scratch makes the examiner's own workspace when a workbook is first
    used, and close() erases it."""

    def __init__(
        self,
        workspace: Any = None,
        *,
        verification: Any = None,
        scratch: Callable[[], Any] | None = None,
    ) -> None:
        self.workspace = workspace
        self.verification = verification
        self.scratch = scratch
        self.own: Any = None
        self.placed: dict[str, str] = {}
        self.rendered: dict[str, Pages] = {}
        self.files: dict[str, bytes] = {}
        self.places: dict[str, str] = {}
        # Whether the files are in the examiner's own workspace, for run.
        self.given = False
        self.placing = asyncio.Lock()

    def hold(
        self, files: Sequence[Delivered], places: Mapping[str, str] | None = None
    ) -> None:
        """The files examined together, and where the project's files lie in
        the workspace when that is not under their own name."""
        self.files = {file.name: file.content for file in files}
        self.given = False
        self.places = dict(places or {})

    async def _beside(self, page: str, seconds: float) -> dict[str, bytes]:
        """What the page loads from its folder: the workspace's files, then the
        examined ones. A project's files lie in a folder of their own from the
        second message on, and a review has no workspace: the page was then
        opened without its program, and judged on an empty screen (2027-01-02)."""
        from services.orchestrator import use_tools

        near: dict[str, bytes] = {}
        if self.workspace is not None:
            near = await use_tools.beside(
                self.workspace, self.places.get(page, page), seconds
            )
        folder, size = PurePosixPath(page).parent, 0
        for name, content in self.files.items():
            path = PurePosixPath(name)
            size += len(content)
            if name != page and path.is_relative_to(folder) and size <= NEAR_BYTES:
                near[path.relative_to(folder).as_posix()] = content
        return near

    async def _own(self) -> Any:
        if self.own is None:
            if self.scratch is None:
                raise Unavailable("no_workspace")
            workspace = self.scratch()
            try:
                await workspace.prepare()
            except BaseException:
                self.own = workspace
                await self.close()
                raise
            self.own = workspace
        return self.own

    async def close(self) -> None:
        """Erase the examiner's own workspace, if one was made, and the copies
        it placed in the turn's. Never raises."""
        if self.workspace is not None and self.placed:
            from services.orchestrator.use_evidence import HARNESS_AREA

            self.placed = {}
            try:
                await self.workspace.invoke(
                    "run_command",
                    {
                        "command": "rm -rf " + HARNESS_AREA + OWN_FOLDER,
                        "timeout_seconds": 10,
                        "memory_mb": 128,
                    },
                    15,
                )
            except Exception as error:  # noqa: BLE001 - the area is never saved
                log.warning(
                    "examiner_copies_not_removed error=%s", type(error).__name__
                )
        workspace, self.own, self.given = self.own, None, False
        if workspace is None:
            return
        try:
            await workspace.cleanup()
        except Exception as error:  # noqa: BLE001 - logged, the result stands
            log.warning("examiner_workspace_cleanup error=%s", type(error).__name__)

    async def recalculate(self, name: str, content: bytes, seconds: float) -> bytes:
        workspace = self.workspace if self.workspace is not None else await self._own()
        result = await workspace.invoke(
            "recalculate",
            {
                "content": base64.b64encode(content).decode(),
                "timeout_seconds": max(1.0, seconds - 5),
            },
            seconds,
        )
        if not isinstance(result, dict) or result.get("error"):
            raise Unavailable(
                safe_code(
                    result.get("error") if isinstance(result, dict) else "",
                    "engine_error",
                )
            )
        if not result.get("recalculated"):
            return content
        return base64.b64decode(str(result["content"]), validate=True)

    async def what_if(
        self,
        name: str,
        content: bytes,
        edits: list[dict[str, Any]],
        read: list[str],
        seconds: float,
    ) -> dict[str, Any]:
        from pydantic import ValidationError

        from services.orchestrator import use_tools

        from services.orchestrator.use_evidence import HARNESS_AREA

        digest = hashlib.sha256(content).hexdigest()
        # During a turn: a private copy in the area of the turn's workspace
        # the harness owns (never saved, never one of the turn's files; the
        # engine itself works on a copy of that copy). No second workspace
        # is started beside a running turn. After the turn: the examiner's own.
        folder = (HARNESS_AREA if self.workspace is not None else "") + OWN_FOLDER
        path = self.placed.get(digest) or (
            f"{folder}/{digest[:16]}{PurePosixPath(name).suffix.lower()}"
        )
        try:
            arguments = use_tools.arguments(
                "use_file", json.dumps({"path": path, "edits": edits, "read": read})
            )
        except ValidationError as error:
            return {
                "error": "invalid action: "
                + json.dumps(
                    error.errors(include_input=False, include_url=False), default=str
                )[:400]
            }
        workspace = self.workspace if self.workspace is not None else await self._own()
        if digest not in self.placed:
            await workspace.write_bytes(path, content, min(seconds, 60))
            self.placed[digest] = path
        result = await workspace.invoke(
            "use_file", arguments, min(seconds, use_tools.FILE_SECONDS)
        )
        outcome = dict(result)
        failure = str(outcome.get("error") or "")
        if failure and (failure.startswith("office_") or failure == "use_file_timeout"):
            outcome["unavailable"] = True
        return outcome

    async def pages(self, name: str, content: bytes, seconds: float) -> Pages:
        from services.retrieval import deliverable_render

        digest = hashlib.sha256(content).hexdigest()
        if digest in self.rendered:
            return self.rendered[digest]
        try:
            rendered = await asyncio.to_thread(
                deliverable_render.render_pages,
                content,
                PurePosixPath(name).suffix.lower(),
                timeout=min(seconds, PAGE_SECONDS),
            )
        except deliverable_render.RenderUnavailable as error:
            reason = str(error)
            raise Unavailable(
                "render_" + reason if reason.isidentifier() else "render_unavailable"
            ) from None
        laid_out = Pages(
            rendered.total,
            tuple(page.jpeg for page in rendered.pages[:LOOK_PAGES]),
            rendered.filled,
            rendered.landscape,
            rendered.outside,
        )
        self.rendered[digest] = laid_out
        return laid_out

    async def app(
        self,
        name: str,
        content: bytes,
        steps: list[dict[str, Any]],
        seconds: float,
        picture: bool = False,
    ) -> dict[str, Any]:
        from pydantic import ValidationError

        from services.orchestrator import app_render, use_tools

        if len(content) > use_tools.APP_BYTES:
            return {"error": "file_size_limit"}
        try:
            validated = [
                use_tools.AppStep.model_validate(step).model_dump() for step in steps
            ]
        except ValidationError as error:
            return {
                "error": "invalid step: "
                + json.dumps(
                    error.errors(include_input=False, include_url=False), default=str
                )[:400]
            }
        from services.orchestrator.examiner_observe import STEP_READ

        # Each step's text is compared with the step before it: more of the
        # page is read than a writer's own use of it reports.
        result = await app_render.use(
            content,
            validated,
            [*use_tools.READ_ALL, *(["picture"] if picture else [])],
            seconds,
            step_text=STEP_READ,
            longest=app_render.USE_LONG_SECONDS,
            beside=await self._beside(name, min(seconds, 60)),
        )
        if result.get("error") == "app_runtime_unavailable":
            return {
                "error": "app_runtime_" + str(result.get("reason") or "unavailable"),
                "unavailable": True,
            }
        return result

    async def run(self, command: str, seconds: float) -> dict[str, Any]:
        """One command in a new copy of the delivered files, in the examiner's own
        workspace (never the turn's): "output", "exit_code", "timed_out". Each one
        is a container of its own, so a server it starts ends with it."""
        async with self.placing:
            workspace = await self._own()
            if not self.given:
                await workspace.write_bytes(
                    OWN_FOLDER + "/given.tar", packed(self.files), 60
                )
                self.given = True
        place = f"{OWN_FOLDER}/run-{uuid4().hex}"
        result = await workspace.invoke(
            "run_command",
            {
                "command": f"{ENDS_WITH_IT}\nmkdir -p {place} && "
                f"tar -xf {OWN_FOLDER}/given.tar -C {place} && cd {place}"
                f" || exit 97\n{command}",
                "timeout_seconds": seconds,
                "memory_mb": 512,
            },
            seconds + 10,
        )
        if result.get("error"):
            raise Unavailable(safe_code(str(result["error"]), "command_refused"))
        return dict(result)

    async def tests(self, names: Sequence[str], seconds: float) -> TestRun | None:
        """The delivered tree's Python tests, run in a copy of the turn's
        workspace; when the examiner cannot run a tree's tests itself, the
        harness's own record of the test command the work ran
        (code_verification.Verification), said as such."""
        tested = [
            path
            for path in (PurePosixPath(name) for name in names)
            if path.suffix == ".py"
            and (path.name.startswith("test") or path.stem.endswith("_test"))
        ]
        own = (
            await self._run_tests(seconds)
            if tested and self.workspace is not None
            else None
        )
        if own is not None:
            return own
        runs = getattr(self.verification, "runs", None)
        if isinstance(runs, list) and runs and isinstance(runs[-1], dict):
            last = runs[-1]
            status = self.verification.status()
            code = last.get("exit_code")
            return TestRun(
                str(last.get("command") or "")[:300],
                code if isinstance(code, int) else None,
                "",
                "not run again by the examiner: this is the harness's record of "
                "the last test command the work itself ran during the turn "
                f"(status {getattr(status, 'status', 'unknown')}: "
                f"{getattr(status, 'reason', '')})",
            )
        if tested and self.workspace is not None:
            raise Unavailable("no_test_runner")
        return None

    async def _run_tests(self, seconds: float) -> TestRun | None:
        """One run of the Python tests in a copy of the workspace (the
        workspace itself is never written); None when no runner here finds a
        test to run."""
        for command in (
            "python3 -m pytest -q -x --no-header",
            "python3 -m unittest discover -v",
        ):
            result = await self.workspace.invoke(
                "run_command",
                {
                    "command": "rm -rf /tmp/examiner-tree && "
                    "cp -a . /tmp/examiner-tree 2>/dev/null || "
                    "{ echo " + COPY_FAILED + "; exit 97; }; "
                    "cd /tmp/examiner-tree && " + command,
                    "timeout_seconds": max(1.0, min(TEST_SECONDS, seconds - 5)),
                    "memory_mb": 512,
                },
                seconds,
            )
            output = str(result.get("output") or "").strip()
            if result.get("error") or output.startswith(COPY_FAILED):
                raise Unavailable("copy_failed")
            if "No module named pytest" in output or "Ran 0 tests" in output:
                continue
            code = result.get("exit_code")
            return TestRun(
                command,
                code if isinstance(code, int) else None,
                output,
                "run by the examiner in a copy of the workspace"
                + ("; stopped at its time limit" if result.get("timed_out") else ""),
            )
        return None


# ---- what the person provided ----------------------------------------------------


@dataclass(frozen=True)
class Provided:
    """A file the person provided to the work: a base file of the session,
    by its project path, at the version the turn started from."""

    name: str
    file_id: str
    version_id: str


# ---- what the turn delivered -----------------------------------------------------


@dataclass
class Change:
    """A changed version of an existing project file: the bytes the turn
    wants to write, how the change stands (examiner.STANDINGS), why it was
    not applied when it was not, and the approval asked for it."""

    content: bytes
    state: str
    reason: str = ""
    approval: str = ""
    preview: bytes = b""


@dataclass
class Collector:
    """The bytes of what the turn published, by their digest and by name."""

    files: dict[str, tuple[str, bytes]] = field(default_factory=dict)
    size: int = 0
    dropped: int = 0
    # The preview published with each file, kept only when a version may have
    # to be published again (govern mode: the best examined version is kept).
    previews: dict[str, bytes] | None = None
    # Project files the turn changed, by project path (work_save.note_change,
    # project_document_tools.publish_revision), and how a file delivered
    # through a publication stands when it is a changed version.
    changes: dict[str, Change] = field(default_factory=dict)
    states: dict[str, str] = field(default_factory=dict)
    # The files the save could not store, by name: their bytes and why
    # (refused_files.py). One published since is delivered.
    refused: dict[str, tuple[bytes, str]] = field(default_factory=dict)
    # The files the project already holds and the turn gave as they are.
    held: dict[str, bytes] = field(default_factory=dict)

    def add(self, name: str, content: bytes, preview: Any = b"") -> None:
        self.refused.pop(name, None)
        digest = hashlib.sha256(content).hexdigest()
        if digest in self.files:
            self.files[digest] = (name, content)
            return
        if self.size + len(content) > KEPT_BYTES:
            self.dropped += 1
            return
        self.size += len(content)
        self.files[digest] = (name, content)
        if self.previews is not None:
            self.previews[digest] = bytes(preview)


current: ContextVar[Collector | None] = ContextVar("atlas_examiner", default=None)


def delivered(name: str, content: bytes, preview: Any = b"") -> None:
    """A file the turn published (terminal_client.ProjectPublisher): kept for
    the examination when one runs on this turn, else nothing."""
    collector = current.get()
    if collector is not None:
        collector.add(name, content, preview)


def refused(name: str, content: bytes, reason: str) -> None:
    """A file the turn wrote and the project refused to store: examined as
    written and not delivered when an examination runs on this turn."""
    collector = current.get()
    if collector is not None and name:
        collector.refused[name] = (content, reason)


def held(name: str, content: bytes) -> None:
    """A file the project already holds, given to the person as it is: read by
    the examination when one runs on this turn."""
    collector = current.get()
    if collector is None or not name or name in collector.held:
        return
    if collector.size + len(content) > KEPT_BYTES:
        collector.dropped += 1
        return
    collector.size += len(content)
    collector.held[name] = content


def held_files(collector: Collector, named: set[str], turn: int) -> list[Delivered]:
    """The files given as they are, unless the turn changed them since."""
    return [
        Delivered(name, content, turn, AS_IT_IS)
        for name, content in collector.held.items()
        if name not in named
    ]


def refused_files(collector: Collector, named: set[str], turn: int) -> list[Delivered]:
    """The files the save could not store, as the examination reads them."""
    return [
        Delivered(name, content, turn, REFUSED, reason)
        for name, (content, reason) in collector.refused.items()
        if name not in named
    ]


def changed(
    name: str,
    content: bytes,
    state: str,
    reason: str = "",
    approval: str = "",
    preview: Any = b"",
) -> None:
    """A project file the turn changed, with the bytes it wants to write and
    what became of the change: kept for the examination when one runs on
    this turn, else nothing. A changed version is examined like a delivered
    file, applied or not."""
    collector = current.get()
    if collector is None or not name:
        return
    earlier = collector.changes.get(name)
    if (
        earlier is not None
        and earlier.content == content
        and earlier.approval
        and not approval
    ):
        # The same bytes, already recorded with the approval asked for them:
        # that record says how the change stands.
        return
    size = len(content) - (len(earlier.content) if earlier is not None else 0)
    if collector.size + size > KEPT_BYTES:
        collector.dropped += 1
        return
    collector.size += size
    collector.changes[name] = Change(content, state, reason, approval, bytes(preview))
    collector.states[name] = state


def applied(name: str) -> None:
    """A changed version of an existing project file was published as its
    current version: the delivered file is examined as such."""
    collector = current.get()
    if collector is not None and name:
        collector.changes.pop(name, None)
        collector.states[name] = "applied"


def base_places(tools: Any) -> dict[str, str]:
    """Where the files the turn started from lie in its workspace."""
    from services.orchestrator import work_save

    session = getattr(getattr(tools, "execution", None), "session", None)
    base = session.get("base_file_versions") if isinstance(session, dict) else None
    return work_save.base_places(base)


def changed_versions(
    collector: Collector, named: set[str], turn: int
) -> list[Delivered]:
    """The changed versions no publication delivered, as examined files."""
    return [
        Delivered(name, change.content, turn, change.state)
        for name, change in collector.changes.items()
        if name not in named
    ]


# ---- one turn --------------------------------------------------------------------

_gate: asyncio.Semaphore | None = None


def gate() -> asyncio.Semaphore:
    global _gate
    if _gate is None:
        _gate = asyncio.Semaphore(JUDGEMENTS)
    return _gate


def log_event(
    session: str, turn: int, result: Result, mode: str = "shadow", **more: Any
) -> None:
    """The journal's event: counts and codes, never a word of the person's
    messages, of the files or of a model's answer."""
    log.warning(
        json.dumps(
            {
                "event": "examiner",
                "mode": mode,
                "session": session,
                "turn": turn,
                **examiner.counts(result),
                **more,
            }
        )
    )


class Examination:
    """The examination of one Work turn (see the module's description)."""

    # True of the examination that governs its turn (examiner_govern.Governed).
    governed = False

    def __init__(
        self,
        messages: Sequence[str],
        writer: str | None,
        broker: Any,
        session: str,
        *,
        complete: Complete | None = None,
        conversation: str = "",
        base: Sequence[Any] = (),
    ) -> None:
        self.messages = list(messages)
        # The session's base files (file and version identifiers): what the
        # person provided to the work.
        self.base = [
            (str(version["file_id"]), str(version["version_id"]))
            for version in base
            if isinstance(version, dict)
            and version.get("file_id")
            and version.get("version_id")
        ]
        self.shown: Material | None = None
        # The versions of the files the conversation delivered (file_versions.py).
        self.versions: Any = None
        # What the turn's own history holds of the person's messages, and the
        # earlier ones it lacks because their turns did not complete (_said).
        self.heard = list(messages)
        # Each lost turn as it was said: the person's message, what the
        # transcript keeps of the answer ("" when it keeps none), and how many
        # of the person's messages in the turn's history were said before it.
        self.lost: list[tuple[str, str, int]] = []
        self.turn = max(1, len(self.messages))
        self.broker = broker
        self.session = session
        self.conversation = conversation
        self.project_privacy: Any = None
        self.unread = ""
        self.exam_seconds = 0.0
        self.usage = Usage()
        self.caller = GatewayCaller(writer, complete)
        self.collector = Collector()
        current.set(self.collector)
        self.started = time.monotonic()
        self.level: privacy.Level = privacy.current()
        self.observation: Observation | None = None
        self.files: list[Delivered] | None = None
        self.not_kept = 0
        self.observe_seconds = 0.0
        self.skipped = ""
        self.in_turn = Decimal(0)
        self.said: asyncio.Task[None] = asyncio.create_task(
            self._said(), name="examiner-messages"
        )
        self.provided: asyncio.Task[list[Provided]] = asyncio.create_task(
            self._provided(), name="examiner-provided"
        )
        self.exam: asyncio.Task[Exam | None] = asyncio.create_task(
            self._exam(), name="examiner-exam"
        )

    async def _said(self) -> None:
        """The project's privacy level, and every message of the person in
        this conversation. The transcript keeps the question of each turn,
        of a failed or stopped turn too; the history a later turn is given
        holds the completed turns only, so a turn that follows a failed one
        would be examined, and worked, without the request. Never raises."""
        try:
            status, project = await self.broker.public("GET", "")
        except Exception as error:  # noqa: BLE001 - no exam, said in the event
            self.unread = "project_" + type(error).__name__
            return
        if status != 200:
            self.unread = "project_unavailable"
            return
        self.project_privacy = project.get("privacy")
        if not self.conversation:
            return
        try:
            status, listing = await self.broker.public(
                "GET", f"conversations/{self.conversation}/turns"
            )
        except Exception as error:  # noqa: BLE001 - the turn's own history serves
            log.warning("examiner_turns_unread error=%s", type(error).__name__)
            return
        turns = listing.get("items") if status == 200 else None
        asked: list[tuple[str, str, str]] = []
        for turn in turns if isinstance(turns, list) else []:
            if not isinstance(turn, dict):
                continue
            said: dict[str, list[str]] = {"question": [], "answer": []}
            for reference in turn.get("content_refs") or []:
                text = reference.get("text") if isinstance(reference, dict) else None
                if isinstance(text, str) and text.strip():
                    said.setdefault(str(reference.get("kind")), []).append(text)
            answer = "\n\n".join(said["answer"])
            asked.extend(
                (str(turn.get("state") or ""), question, answer)
                for question in said["question"]
            )
        if not asked:
            return
        latest = self.messages[-1] if self.messages else ""
        if latest and asked[-1][1] != latest:
            asked.append(("running", latest, ""))
        # A completed turn is in the turn's history, or older than what the
        # history shows and held by the session's state: only the messages
        # of the turns that did not complete are lost to the writer.
        held = list(self.heard)
        before = 0
        for state, text, answer in asked[:-1]:
            if text in held:
                held.remove(text)
                before += 1
            elif state != "completed":
                self.lost.append((text, answer, before))
        self.messages = [text for _, text, _ in asked]
        self.turn = max(1, len(self.messages))

    async def _provided(self) -> list[Provided]:
        """The files the person provided, by name: the first PROVIDED_LISTED
        base files of the session, read from the project within
        PROVIDED_SECONDS. A file that cannot be looked up is left out. Never
        raises."""
        if not self.base:
            return []
        gate = asyncio.Semaphore(PROVIDED_REQUESTS)

        async def one(file_id: str, version_id: str) -> Provided | None:
            async with gate:
                status, file = await self.broker.public("GET", "files/" + file_id)
            name = file.get("relative_path") if status == 200 else None
            if not isinstance(name, str) or not name:
                return None
            return Provided(name, file_id, version_id)

        try:
            async with asyncio.timeout(PROVIDED_SECONDS):
                found = await asyncio.gather(
                    *(one(*version) for version in self.base[:PROVIDED_LISTED]),
                    return_exceptions=True,
                )
        except Exception as error:  # noqa: BLE001 - examined without them
            log.warning("examiner_provided_unread error=%s", type(error).__name__)
            return []
        return [item for item in found if isinstance(item, Provided)]

    async def material(self) -> Material | None:
        """The provided files as the judge is shown them, read once per turn
        (a base version never changes): the text of the first
        examiner_observe.MATERIAL_FILES, the ones the person's messages name
        first, each read from the project's store within MATERIAL_BYTES; the
        others by name. A file that cannot be read says so. None when the
        person provided nothing, or when no independent reader may be asked
        at this level (nothing is read then). Never raises."""
        from services.orchestrator import examiner_observe

        if self.shown is not None:
            return self.shown
        if not self.base or privacy.owned_only():
            return None
        try:
            listed = await self.provided
        except Exception:  # noqa: BLE001 - examined without them
            return None
        if not listed:
            return None
        said = "\n".join(self.messages).casefold()

        def named(item: Provided) -> bool:
            # The person names the file they speak of: its path or its name.
            path = item.name.casefold()
            return path in said or PurePosixPath(path).name in said

        ordered = sorted(listed, key=lambda item: not named(item))
        chosen = ordered[: examiner_observe.MATERIAL_FILES]

        async def one(item: Provided) -> FileObservation:
            try:
                content = await self.broker.content(
                    item.file_id, item.version_id, MATERIAL_BYTES
                )
            except Exception as error:  # noqa: BLE001 - said in the observation
                return examiner_observe.unread(item.name, examiner.cause_of(error))
            return await examiner_observe.provided(item.name, bytes(content))

        try:
            async with asyncio.timeout(MATERIAL_SECONDS):
                files = list(await asyncio.gather(*(one(item) for item in chosen)))
        except TimeoutError:
            files = [examiner_observe.unread(item.name, "timeout") for item in chosen]
        left_out = [item.name for item in ordered[len(chosen) :]]
        more = len(self.base) - len(listed)
        if more > 0:
            left_out.append(f"({more} more, not looked up)")
        self.shown = Material(files, left_out)
        return self.shown

    def unheard(self) -> list[str]:
        """The person's earlier messages that the turn's own history does not
        hold because their turns failed, stopped or were set aside, oldest
        first."""
        return [question for question, _, _ in self.lost]

    async def _exam(self) -> Exam | None:
        from packages.provider_calls import ProviderCalls, use

        # This task's calls are the examiner's: the request's own record of
        # provider calls never waits for them (provider_calls.py).
        use(ProviderCalls())
        started = time.monotonic()
        await asyncio.shield(self.said)
        if self.unread:
            self.usage.failed.append(FailedCall("exam", self.unread))
            return None
        # The project's level holds for the examiner's calls as for the turn's.
        privacy.elevate(self.project_privacy)
        self.level = privacy.current()
        try:
            # The names of the files the person provided, when there are any
            # (their lookup is bounded: the exam never waits longer).
            names = [item.name for item in await self.provided]
            return await examiner.write_exam(
                self.messages, self.caller, self.usage, provided=names
            )
        finally:
            self.exam_seconds = time.monotonic() - started

    def _delivered(self, tools: Any) -> list[Delivered]:
        """The files the turn delivered, with the bytes it published."""
        if self.files is not None:
            return self.files
        by_name = {name: content for name, content in self.collector.files.values()}
        files: list[Delivered] = []
        receipts = getattr(tools, "deliverables", None)
        for receipt in receipts if isinstance(receipts, list) else []:
            if not isinstance(receipt, dict):
                continue
            kept = self.collector.files.get(str(receipt.get("sha256") or ""))
            name = str(receipt.get("relative_path") or (kept[0] if kept else ""))
            content = kept[1] if kept else by_name.get(name)
            if not name or content is None:
                self.not_kept += 1
                continue
            files.append(
                Delivered(name, content, self.turn, self.collector.states.get(name, ""))
            )
        # The project files the turn changed in place, applied or not, are
        # examined like the files it delivered.
        files.extend(
            changed_versions(self.collector, {file.name for file in files}, self.turn)
        )
        files.extend(
            refused_files(self.collector, {file.name for file in files}, self.turn)
        )
        files.extend(
            held_files(self.collector, {file.name for file in files}, self.turn)
        )
        self.files = files
        return files

    def _judgeable(self) -> bool:
        """False once it is known that no judge will read an observation."""
        if self.exam.cancelled():
            return False
        if not self.exam.done():
            return True
        exam = self.exam.result() if self.exam.exception() is None else None
        return exam is not None and bool(exam.file_checks())

    async def observe(self, tools: Any, turn_seconds_left: float) -> None:
        """Describe the delivered files while the workspace exists, within the
        observation's bound and the turn's own time. Never raises (but lets a
        cancellation of the turn through)."""
        try:
            files = self._delivered(tools)
            if not files or not self._judgeable():
                return
            bound = min(observe_seconds(), turn_seconds_left - TURN_MARGIN_SECONDS)
            if bound < 2:
                self.skipped = "no_time_left"
                return
            started = time.monotonic()
            instruments = ProductInstruments(
                getattr(tools, "workspace", None),
                verification=getattr(tools, "verification", None),
            )
            instruments.hold(files, base_places(tools))
            from services.orchestrator.examiner_observe import observe

            try:
                async with asyncio.timeout(bound + 2):
                    self.observation = await observe(files, instruments, bound)
            except TimeoutError:
                self.skipped = "bound_exceeded"
            self.observe_seconds = time.monotonic() - started
            if self.skipped:
                log.warning(
                    json.dumps(
                        {
                            "event": "examiner_observation_skipped",
                            "reason": self.skipped,
                            "bound_seconds": round(bound, 1),
                        }
                    )
                )
        except Exception as error:  # noqa: BLE001 - shadow: the turn never sees it
            self.skipped = "error_" + type(error).__name__
            log.warning("examiner_observe_failed error=%s", type(error).__name__)

    def finish(self, tools: Any, model: Any, terminal: str) -> None:
        """End of the turn (no waiting here): count what the exam cost so
        far in the turn's spend, then hand the judgement to its own task."""
        try:
            if current.get() is self.collector:
                current.set(None)
            if terminal == "cancelled":
                self.exam.cancel()
                log.warning(
                    json.dumps(
                        {
                            "event": "examiner",
                            "mode": "shadow",
                            "session": self.session,
                            "turn": self.turn,
                            "state": "skipped",
                            "reason": "turn_cancelled",
                        }
                    )
                )
                return
            files = self._delivered(tools)
            self.versions = getattr(tools, "file_versions", None)
            self.in_turn = self.usage.cost_eur
            if self.in_turn > 0:
                from packages.provider_calls import add_cost

                add_cost(self.in_turn)
                if model is not None and isinstance(
                    getattr(model, "spent", None), Decimal
                ):
                    model.spent += self.in_turn
            asked = True if getattr(model, "file_requested", None) is True else None
            task = asyncio.create_task(
                self._judgement(files, asked, terminal), name="examiner-judgement"
            )
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        except Exception as error:  # noqa: BLE001 - shadow: the turn never sees it
            log.warning("examiner_finish_failed error=%s", type(error).__name__)

    def _scratch(self) -> Any:
        from services.orchestrator.code_workspace import Workspace

        workspace = Workspace(
            self.session,
            org=self.broker.org,
            project=self.broker.project,
            workspace=str(uuid4()),
            generation=1,
        )
        # The examiner's instruments never reach the network.
        workspace.egress = False
        return workspace

    async def _judgement(
        self, files: list[Delivered], asked: bool | None, terminal: str
    ) -> None:
        """The task that outlives the turn: judge, store, tell the journal.
        Never raises."""
        try:
            await self._judge(files, asked, terminal)
        except Exception as error:  # noqa: BLE001 - shadow: nobody waits for it
            log.warning("examiner_judgement_failed error=%s", type(error).__name__)

    async def _judge(
        self, files: list[Delivered], asked: bool | None, terminal: str
    ) -> None:
        from packages.provider_calls import ProviderCalls, use

        use(ProviderCalls())
        privacy.elevate(self.level)
        instruments = ProductInstruments(scratch=self._scratch)
        instruments.hold(files)
        result: Result | None = None
        standing: list[FileObservation] = []
        try:
            async with asyncio.timeout(JUDGEMENT_SECONDS):
                try:
                    async with asyncio.timeout(EXAM_WAIT_SECONDS):
                        exam = await self.exam
                except Exception as error:  # noqa: BLE001 - no exam: nothing proven
                    self.exam.cancel()
                    self.usage.failed.append(
                        FailedCall("exam", examiner.cause_of(error))
                    )
                    exam = None
                privacy.elevate(self.level)
                previous = await asyncio.to_thread(
                    examiner_store.earlier, self.session, self.turn
                )
                early = examiner.conclude(
                    self.messages,
                    files,
                    exam,
                    self.usage,
                    deliverable_asked=asked,
                    started=self.started,
                    # What the earlier turns left stands when this one
                    # delivered nothing and no file is asked.
                    standing=str((previous or {}).get("state") or "") or None,
                )
                names = {file.name for file in files}
                earlier = [
                    FileObservation(
                        str(item.get("name") or ""),
                        str(item.get("kind") or "file"),
                        str(item.get("text") or ""),
                        item.get("after_message")
                        if isinstance(item.get("after_message"), int)
                        else None,
                    )
                    for item in (previous or {}).get("standing") or []
                    if isinstance(item, dict) and item.get("name") not in names
                ][:STANDING_FILES]
                standing = list(earlier)
                if early is not None:
                    result = early
                else:
                    assert exam is not None
                    async with gate():
                        # A call still receiving output may run on within the
                        # judgement's own time (GatewayCaller.bound).
                        self.caller.until = time.monotonic() + JUDGEMENT_SECONDS - 120
                        result = await examiner.examine(
                            self.messages,
                            files,
                            self.caller,
                            instruments,
                            exam=exam,
                            observation=self.observation,
                            deliverable_asked=asked,
                            earlier=earlier,
                            usage=self.usage,
                            judge_seconds=JUDGEMENT_SECONDS - 120,
                            material=await self.material(),
                            versions=self.versions,
                        )
                    result.seconds = time.monotonic() - self.started
        except TimeoutError:
            self.usage.failed.append(FailedCall("judgement", "deadline"))
        except Exception as error:  # noqa: BLE001 - recorded: nothing is proven
            self.usage.failed.append(FailedCall("judgement", type(error).__name__))
        finally:
            await instruments.close()
        if result is None:
            result = Result(
                "not_proven",
                reason="judgement_not_completed",
                calls=self.usage.calls,
                failed_calls=list(self.usage.failed),
                cost_eur=self.usage.cost_eur,
                seconds=time.monotonic() - self.started,
                files=len(files),
            )
        if self.not_kept or self.collector.dropped:
            result.could_not_run.append("delivery:bytes_not_kept")
        if self.skipped:
            result.could_not_run.append("observation:" + self.skipped)
        standing = [*standing, *result.observed][-STANDING_FILES:]
        profiles = {
            "writer_profile": self.caller.writer or "",
            "judge_profile": self.caller.judge_profile or "",
            "second_profile": self.caller.second_profile or "",
        }
        await asyncio.to_thread(
            examiner_store.save,
            self.session,
            self.turn,
            {
                **result.record(),
                **profiles,
                "terminal": terminal,
                "privacy": self.level,
                "standing": [asdict(item) for item in standing],
            },
        )
        log_event(
            self.session,
            self.turn,
            result,
            terminal=terminal,
            privacy=self.level,
            observe_seconds=round(self.observe_seconds, 1),
            cost_in_turn_eur=str(self.in_turn),
            **profiles,
        )


def person_texts(request: Any) -> list[str]:
    """The person's own messages in a request's history: never the parts of
    the project's context a project turn carries as messages (instructions,
    memory, session state, passages: session_context.component)."""
    from packages import context_usage

    registered = context_usage.parts.get() or {}
    return [text for text in request.person_texts if text not in registered]


def start(
    request: Any,
    broker: Any,
    session: str,
    saved_reply: str | None = None,
    base: Sequence[Any] | None = None,
) -> Examination | None:
    """Begin the examination of a Work turn, or None when the examiner is off
    (or the turn only acknowledges a saved memory). base: the session's base
    files, what the person provided to the work. Never raises."""
    chosen = mode()
    if chosen == "off" or saved_reply is not None:
        return None
    try:
        own = request.__dict__.get("person_messages")
        said = [
            str(message)
            for message in (own if isinstance(own, list) else person_texts(request))
        ]
        writer = str(getattr(request, "model", "") or "") or None
        # A project turn: the transcript of its conversation holds every
        # message of the person. Behind the chat, the chat sends them all.
        conversation = (
            "" if isinstance(own, list) else str(request.conversation_id or "")
        )
        if chosen == "govern":
            from services.orchestrator.examiner_govern import Governed

            return Governed(
                said,
                writer,
                broker,
                session,
                request=request,
                conversation=conversation,
                base=base or (),
            )
        return Examination(
            said, writer, broker, session, conversation=conversation, base=base or ()
        )
    except Exception as error:  # noqa: BLE001 - shadow: the turn never sees it
        log.warning("examiner_start_failed error=%s", type(error).__name__)
        return None


async def idle() -> None:
    """Wait for the judgements in flight (tests, an orderly stop)."""
    while tasks:
        await asyncio.gather(*list(tasks), return_exceptions=True)
        # A finished task leaves the set in a callback of its own: without a
        # yield, gathering finished ones alone never lets it run.
        await asyncio.sleep(0)
