"""A change of a file the person already has is examined like a delivered
file, on the bytes the turn wants to write, and what the person is told about
its approval is what the approvals really are. All names and contents below
are invented."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import functools
import hashlib
import io
import json
import os
from pathlib import PurePosixPath
import tarfile
import tempfile
import time
import unittest
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from packages.limits import ProviderFailure
from services.orchestrator import (
    code_mode,
    code_tools,
    examiner,
    examiner_govern,
    examiner_store,
    examiner_turn,
    waiting_changes,
    work_save,
)
from services.orchestrator import project_document_tools as documents
from services.orchestrator.chat_schema import ChatRequest
from services.orchestrator.interactions import Interaction
from services.orchestrator.loop import (
    Call,
    CodeResult,
    GatewayError,
    Reservation,
    Turn,
)
from services.orchestrator.terminal_client import ProjectPublisher, VerifiedDocument
from services.retrieval.project_files import stored_preview
from services.retrieval.project_identity import ProjectError
from patch_changes import listed
import proposals_double

ORG = "123e4567-e89b-12d3-a456-426614174000"
PROJECT = "123e4567-e89b-12d3-a456-426614174002"
SESSION = "123e4567-e89b-12d3-a456-426614174004"
CONVERSATION = "123e4567-e89b-12d3-a456-426614174006"
FOLDER = "123e4567-e89b-12d3-a456-426614174020"
EARLIER = "The table of the cooperative's monthly subsidy: 600 each month"
ASKED = "The subsidy becomes 650 from July, update the file"
ASKED_FR = "La subvention passe à 650 à partir de juillet, mets le fichier à jour"
RAISED = "From July the subsidy is 650"
KEPT = "Before July the subsidy stays 600"
CHECKS: list[dict[str, Any]] = [
    {"id": "C1", "statement": RAISED, "expected": "650", "critical": True},
    {"id": "C2", "statement": KEPT, "expected": "600", "critical": True},
]
# A settings file edited in place, and the workbook published over itself.
SETTINGS = "subsidy.yaml"
OLD = b"subsidy:\n  january: 600\n  july: 600\n"
WRONG = b"subsidy:\n  january: 600\n  july: 605\n"
RIGHT = b"subsidy:\n  january: 600\n  july: 650\n"
LOST = b"subsidy:\n  july: 650\n"
BOOK = "subsidies.xlsx"
EDIT = Call("e", "edit_file", json.dumps({"path": FOLDER + "/" + SETTINGS}))
REVISE = Call("r", "publish_document", json.dumps({"path": BOOK}))
NEW_NOTE = Call("n", "publish_document", json.dumps({"path": "note.md"}))
WRITE = Call("w", "write_file", json.dumps({"path": "summary.md"}))
SUMMARY = b"# Subsidy\n\nJanuary to June: 600. From July: 650.\n"
# A summary that misses the new amount, an appendix beside it, and the calls
# that remove the summary from the workspace or put the settings file back
# as the project holds it.
MISSED = SUMMARY.replace(b"650", b"605")
APPENDIX = b"# Appendix\n\nThe cooperative meets in the boathouse.\n"
WRITE_APPENDIX = Call("a", "write_file", json.dumps({"path": "appendix.md"}))
REMOVE = Call("d", "remove_file", json.dumps({"path": "summary.md"}))
REVERT = Call(
    "u", "edit_file", json.dumps({"path": FOLDER + "/" + SETTINGS, "undo": True})
)


@functools.cache
def workbook(july: int) -> bytes:
    """The workbook of the subsidies, with the given amount from July."""
    import openpyxl

    book = openpyxl.Workbook()
    sheet = book.worksheets[0]
    sheet.title = "Subsidies"
    sheet.append(("Month", "Subsidy"))
    for month in ("January", "April"):
        sheet.append((month, 600))
    for month in ("July", "October"):
        sheet.append((month, july))
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


def judged(observation: str) -> dict[str, str]:
    return {
        "C1": "proven" if "650" in observation else "failed",
        "C2": "proven" if "600" in observation else "failed",
    }


def digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def archive(files: dict[str, bytes]) -> str:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as packed:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            packed.addfile(info, io.BytesIO(content))
    return base64.b64encode(buffer.getvalue()).decode()


@dataclass
class World:
    """An invented project: its files, the turn's workspace, its broker."""

    project: dict[str, bytes]
    # What the person answers to each approval, in order: "allowed", "denied",
    # "expired" (once the turn is over), or "waiting" (still, afterwards).
    answers: list[str] = field(default_factory=list)
    level: str = "standard"
    workspace: dict[str, bytes] = field(default_factory=dict)
    versions: dict[str, int] = field(default_factory=dict)
    approvals: list[dict[str, Any]] = field(default_factory=list)
    posted: list[tuple[str, bytes]] = field(default_factory=list)
    published: list[tuple[str, bytes, bool]] = field(default_factory=list)
    # The preview each publication came with, by name.
    previews: dict[str, bytes] = field(default_factory=dict)
    written: list[str] = field(default_factory=list)
    progress: list[dict[str, Any]] = field(default_factory=list)
    session: dict[str, Any] = field(default_factory=dict)
    terminal: str = ""
    # The project's files as the workspace received them when the turn began.
    baseline: dict[str, bytes] = field(default_factory=dict)
    # The turn before this one, under another session of the conversation, and
    # what the workspace says of this turn's start (code_workspace.metadata).
    earlier: World | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.proposals = proposals_double.Proposals(
            lambda: self.answers.pop(0) if self.answers else "allowed",
            self.accepted,
            CONVERSATION,
        )
        if self.earlier is not None:
            self.earlier.proposals.over()
        self.baseline = dict(self.project)
        self.workspace = {
            FOLDER + "/" + name: data for name, data in self.project.items()
        }
        self.versions = {name: 1 for name in self.project}
        self.metadata = {
            "baseline": "b" * 40,
            "start": {path: digest(data) for path, data in self.workspace.items()},
            "carried": 0,
        }
        self.session.update(
            id=SESSION,
            conversation_id=CONVERSATION,
            project_id=PROJECT,
            revision=0,
            effective_limits=dict(
                expanded_bytes=100,
                tool_calls=20,
                model_calls=21,
                wall_seconds=900,
                cost_eur=1.0,
                per_call_eur=0.1,
            ),
            base_file_versions=[
                dict(
                    file_id="file-" + name,
                    version_id="v1",
                    folder_id=FOLDER,
                    relative_path=name,
                )
                for name in self.project
            ],
            environment={},
            lease=dict(holder_member_id="member", generation=1),
            pending_approvals=[],
        )

    def accepted(self, name: str, content: bytes) -> dict[str, Any] | None:
        """The store writes what the person accepted, and nothing else: here a
        version with no deliverable of its own."""
        self.posted.append((name, content))
        self.project[name] = content
        self.versions[name] += 1
        return None

    def file(self, name: str) -> dict[str, Any]:
        return dict(
            id="file-" + name,
            folder_id=FOLDER,
            relative_path=name,
            version_id=f"v{self.versions[name]}",
            revision=self.versions[name],
            sha256=digest(self.project[name]),
            mime="text/plain",
        )

    def patch(self) -> str:
        chunks = []
        for path, content in self.workspace.items():
            name = path.split("/", 1)[1]
            if name not in self.baseline:
                chunks.append(
                    f"diff --git a/{path} b/{path}\nnew file mode 100644\n"
                    f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1 @@\n+new\n"
                )
            elif content != self.baseline[name]:
                chunks.append(
                    f"diff --git a/{path} b/{path}\nindex 1111111..2222222 100644\n"
                    f"--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-old\n+new\n"
                )
        return "".join(chunks)

    async def proposed(self, identifier: str, limit: int) -> bytes:
        return self.proposals.content(identifier)

    async def public(
        self, method: str, tail: str, body: bytes = b"", **more: Any
    ) -> tuple[int, dict[str, Any]]:
        await asyncio.sleep(0)
        if tail.startswith("work-sessions/"):
            return 200, self.session
        if tail == "approvals" or tail.startswith("approvals/"):
            if tail == "approvals" and self.earlier is not None:
                earlier = self.earlier.proposals.public(tail)[1]["items"]
                return 200, {"items": self.proposals.public(tail)[1]["items"] + earlier}
            if tail.endswith("/decision"):
                return 200, {"accepted": True}
            return self.proposals.public(tail)
        if tail == "":
            return 200, {"privacy": self.level, "deliverables_folder_id": FOLDER}
        if tail == "folders":
            return 200, {"items": [{"id": FOLDER, "parent_id": None, "revision": 5}]}
        if tail.startswith("files?"):
            items = [self.file(name) for name in self.project]
            return 200, {"items": items, "next_cursor": None}
        if method == "POST" and tail.endswith("/versions"):
            name = tail.split("/")[1].removeprefix("file-")
            content = body.split(b"application/octet-stream\r\n\r\n", 1)[1]
            content = content.rsplit(b"\r\n--", 1)[0]
            self.posted.append((name, content))
            self.project[name] = content
            self.versions[name] += 1
            return 201, {"id": f"v{self.versions[name]}", "file_id": "file-" + name}
        if tail.startswith("files/"):
            return 200, self.file(tail.split("/")[1].removeprefix("file-"))
        return 200, {"items": []}

    async def content(self, file_id: str, version_id: str, limit: int) -> bytes:
        return self.baseline[file_id.removeprefix("file-")]

    async def call(self, operation: str, data: Any = None, *more: Any) -> Any:
        await asyncio.sleep(0)
        if operation == "events" and isinstance(data, dict):
            self.progress.extend(data.get("progress") or [])
        if operation == "propose":
            name = str(data["effects"]["path"])
            known = len(self.proposals.items)
            given = self.proposals.propose(data, digest(self.project[name]))
            if len(self.proposals.items) > known:
                self.approvals.append(dict(given["approval"], effects=data["effects"]))
            return given
        if operation == "approvals":
            answer = self.answers.pop(0) if self.answers else "allowed"
            alive = timedelta(seconds=120 if answer == "waiting" else -1)
            approval = {
                "id": f"approval-{len(self.approvals) + 1}",
                "action_digest": "digest",
                "expires_at": (datetime.now(timezone.utc) + alive).isoformat(),
                "decision": "pending" if answer == "waiting" else answer,
            }
            self.approvals.append(dict(approval, effects=dict(data["effects"])))
            self.session["pending_approvals"].append(approval)
            return dict(approval)
        place = {"session": SESSION, "workspace": SESSION}
        return dict(
            session=self.session,
            events=[],
            earlier=[place] if self.earlier is not None else [],
        )


def space(world: World) -> Any:
    """The workspace of the turn: the project's files, as the turn left them."""

    async def write_bytes(path: str, content: bytes, timeout: float) -> int:
        world.workspace[path] = content
        world.written.append(path)
        return len(content)

    async def invoke(action: str, *arguments: Any) -> dict[str, Any]:
        if action == "export":
            return {
                "changes": listed(world.patch()),
                "archive": archive(world.workspace),
            }
        if action == "read_file_bytes":
            content = world.workspace[arguments[0]["path"]]
            return {"content": base64.b64encode(content).decode()}
        return {"entries": []}

    async def restore_area(carries: list[str], area: str) -> bool:
        """The area as the earlier session of the conversation left it."""
        assert world.earlier is not None
        left = world.earlier.workspace.items()
        kept = {path: data for path, data in left if path.startswith(area)}
        world.workspace.update(kept)
        return bool(kept)

    made = MagicMock()
    made.prepare = AsyncMock()
    made.cleanup = AsyncMock()
    made.metadata = Mock(side_effect=lambda: dict(world.metadata))
    made.save = Mock(side_effect=world.metadata.update)
    made.restore_area = AsyncMock(side_effect=restore_area)
    made.write_bytes = AsyncMock(side_effect=write_bytes)
    made.invoke = AsyncMock(side_effect=invoke)
    return made


@dataclass
class Outcome:
    item: Interaction
    world: World
    payloads: list[dict[str, Any]] = field(default_factory=list)
    rounds: list[list[dict[str, Any]]] = field(default_factory=list)
    stored: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)

    def calls(self, instructions: str) -> list[dict[str, Any]]:
        return [
            payload
            for payload in self.payloads
            if str(payload["messages"][0]["content"]).startswith(instructions)
        ]

    def observed(self) -> list[str]:
        return [
            str(payload["messages"][1]["content"]).split("OBSERVATION", 1)[1]
            for payload in self.calls(examiner.GRADE_SYS)
        ]

    def reply(self) -> dict[str, Any]:
        (payload,) = self.calls(examiner_govern.REPLY_SYS)
        given: dict[str, Any] = json.loads(payload["messages"][1]["content"])
        return given


def gateway(
    outcome: Outcome, judge: Callable[[str], dict[str, str]], cut: int = 0
) -> Any:
    """The examiner's models; the first cut calls of the judge reach their
    output limit before the first word, as the gateway says it."""
    left = [cut]

    async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
        outcome.payloads.append(payload)
        instructions = payload["messages"][0]["content"]
        if instructions == examiner.GRADE_SYS and left[0]:
            left[0] -= 1
            detail = ProviderFailure("incomplete_provider_answer", "length", 0).detail
            raise GatewayError(
                "provider_error",
                502,
                detail,
                measurements={"reserved_eur": Decimal("0.004")},
            )
        said = payload["messages"][1]["content"]
        if instructions in (examiner.EXAM_SYS, examiner.AUDIT_SYS):
            text = json.dumps({"checks": CHECKS})
        elif instructions == examiner.GRADE_SYS:
            verdicts = [
                {"id": name, "status": status, "evidence": f"Seen for {name}"}
                for name, status in judge(said.split("OBSERVATION", 1)[1]).items()
            ]
            text = json.dumps({"verdicts": verdicts, "summary": "Judge summary"})
        else:
            text = "Evidence reply."
        return {"text": text, "cost_eur": "0.002"}

    return complete


async def run_turn(
    setting: str,
    script: list[Turn],
    *,
    project: dict[str, bytes],
    edits: list[bytes] | None = None,
    revisions: list[bytes] | None = None,
    answers: list[str] | None = None,
    judge: Callable[[str], dict[str, str]] = judged,
    lang: str = "en",
    asked: str = ASKED,
    stop: str = "",
    folder: str | None = None,
    cut: int = 0,
    round_cost: str = "0.001",
    tool_calls: int = 20,
    wall_seconds: int = 900,
    unattended: bool = False,
    chat: bool = False,
    earlier: World | None = None,
    stored: bool = False,
) -> Outcome:
    """One Work turn of a project through process_work, with the real loop
    and the real save of the turn's files. Each edit_file call writes the
    next of edits over the settings file in the workspace; each
    publish_document call on the workbook publishes the next of revisions
    over it, through the real delivery; another publish_document call
    publishes a new note. Each write_file call writes the next of edits as a
    new file of the workspace, and a remove_file call takes one out again.
    round_cost is what each model call costs of the turn's EUR 1; earlier, the
    turn before this one, under another session of the same conversation.
    stored: the project serves the content of its files (the examiner then
    reads them as what the person provided)."""
    world = World(dict(project), list(answers or []), earlier=earlier)
    world.session["effective_limits"].update(
        tool_calls=tool_calls, wall_seconds=wall_seconds
    )
    outcome = Outcome(Interaction(), world)
    pending_edits, pending_revisions = list(edits or []), list(revisions or [])
    broker = MagicMock(org=ORG, project=PROJECT)
    broker.public = AsyncMock(side_effect=world.public)
    broker.call = AsyncMock(side_effect=world.call)
    if stored:
        broker.content = AsyncMock(side_effect=world.content)
    execution = MagicMock(session=world.session, request_id="request")
    execution.broker = broker
    execution.fence = MagicMock(
        return_value=dict(session_id=SESSION, request_id="request", generation=1)
    )
    execution.workspace.return_value = space(world)
    execution.snapshot = AsyncMock()
    execution.check = AsyncMock()

    async def released(operation: str, **changes: Any) -> dict[str, Any]:
        if operation == "release":
            world.terminal = str(changes.get("terminal_state"))
        return {"cleanup_required": False}

    execution.turn = AsyncMock(side_effect=released)
    request = ChatRequest.model_validate(
        dict(
            messages=[dict(role="user", content=text) for text in (EARLIER, asked)],
            conversation_id=CONVERSATION,
            project_id=PROJECT,
            model="atlas-glm",
            lang=lang,
        )
    )
    request.__dict__["approvals_unattended"] = unattended
    if chat:
        # A change, behind the chat, of the file an earlier answer linked.
        request.__dict__.update(
            approvals_unattended=True,
            numbered_copies=True,
            revises_delivered=True,
            earlier_answers=[f"[{BOOK}](/projects/{PROJECT}/files/a/content)"],
        )

    def receipt(name: str, content: bytes) -> dict[str, Any]:
        identifier = "123e4567-e89b-12d3-a456-4266141740" + f"{len(name):02d}"
        return {
            "id": identifier,
            "org_id": ORG,
            "project_id": PROJECT,
            "file_version_id": "123e4567-e89b-12d3-a456-426614174010",
            "download_route": f"/api/atlas/orgs/{ORG}/projects/{PROJECT}"
            f"/deliverables/{identifier}/download",
            "validation": {
                "status": "passed",
                "verifier_exit": 0,
                "artifact_sha256": digest(content),
            },
            "sha256": digest(content),
            "size_bytes": len(content),
            "mime": "application/octet-stream",
            "relative_path": name,
        }

    async def publish(
        self: Any, document: Any, name: str, *rest: Any, **named: Any
    ) -> dict[str, Any]:
        """The publisher: what it stores is what the project now holds. A
        text or a picture meets the store's own check, answered as the API
        does."""
        if PurePosixPath(name).suffix != ".xlsx":
            try:
                stored_preview(name, document.content)
            except ProjectError as refusal:
                raise ProjectError(refusal.status, str(refusal.body["error"])) from None
        revised = named.get("revision_of") is not None
        world.published.append((name, document.content, revised))
        world.previews[name] = document.preview
        if revised:
            world.project[name] = document.content
            world.versions[name] += 1
        examiner_turn.delivered(name, document.content, document.preview)
        return receipt(name, document.content)

    async def execute(tools: Any, call: Call, timeout: float) -> dict[str, Any]:
        path = PurePosixPath(json.loads(call.arguments)["path"])
        if call.name == "edit_file":
            world.workspace[str(path)] = pending_edits.pop(0)
            return {"trust": "untrusted", "edited": str(path)}
        if call.name == "write_file":
            # A new file left in the workspace: the end of the turn saves it.
            world.workspace[FOLDER + "/" + str(path)] = pending_edits.pop(0)
            return {"trust": "untrusted", "written": str(path)}
        if call.name == "remove_file":
            # A file the turn wrote is taken out of the workspace again.
            del world.workspace[FOLDER + "/" + str(path)]
            return {"trust": "untrusted", "removed": str(path)}
        if str(path) != BOOK:
            content = b"# Note\n\nThe subsidy is 650 from July, 600 before.\n"
            examiner_turn.delivered(str(path), content, content)
            tools.deliverables.append(receipt(str(path), content))
            return {"deliverable": receipt(str(path), content), "text": "[note](/d)"}
        content = pending_revisions.pop(0)
        document = VerifiedDocument(content, b"preview", digest(content))
        existing = await work_save.project_file_paths(tools.execution, FOLDER)
        delivery = await documents.deliver(
            tools,
            document,
            path,
            {"id": FOLDER, "revision": 5},
            existing,
            "regenerated",
            [],
            time.monotonic() + timeout,
        )
        if isinstance(delivery, dict):
            return delivery
        made, note, revised = delivery
        documents.record_delivery(tools, made, path, revised)
        return {"deliverable": made, "text": "[workbook](/d)", **note}

    turns = list(script)

    async def complete(messages: list[dict[str, Any]], timeout: float) -> Turn:
        outcome.rounds.append([dict(message) for message in messages])
        await asyncio.sleep(0.01)
        return turns[len(outcome.rounds) - 1]

    async def stopped(req: Any, model: Any, tools: Any, *a: Any, **kw: Any) -> Any:
        await asyncio.sleep(0.05)
        for call in script[0].calls:
            await execute(tools, call, 60)
        if stop == "cancelled":
            # The person stopped the turn.
            raise asyncio.CancelledError
        return CodeResult(text="Explicit stop.", state="stopped", reason=stop)

    async def unanswered(*arguments: Any) -> str:
        """The wait for the person's answer, cut short: a decision, or none."""
        approval = world.session["pending_approvals"][-1]
        return "expired" if approval["decision"] == "pending" else approval["decision"]

    model = MagicMock(
        spec=code_mode.CodeModel,
        spent=Decimal(0),
        input_tokens=0,
        output_tokens=0,
        work_unknown_eur=Decimal(0),
        work_unknown=False,
    )
    model.estimate = Mock(return_value=Reservation(100, Decimal(round_cost)))
    model.complete = AsyncMock(side_effect=complete)
    made = tempfile.TemporaryDirectory()
    environment = {
        "ATLAS_PROJECT_MODE": "1",
        "ATLAS_STABLE": "0",
        "ATLAS_WORK_ENGINE": "",
        "ATLAS_WORK_SAVE": "1",
        "ATLAS_WORK_CARRY": "1",
        "ATLAS_HIDDEN_PROFILES": "",
        "ATLAS_PROVIDER": "",
        "ATLAS_EXAMINER_PROFILE": "",
        "ATLAS_EXAMINER_SECOND_PROFILE": "",
        "ATLAS_SKILLS_ENABLED": "0",
        "ATLAS_MODEL_ROUTER": "0",
        "ATLAS_REMOTE_RUNNERS": "0",
        "ATLAS_EXAMINER": setting,
        # Nobody relays the writer unless a test says so (test_takeover.py).
        "ATLAS_WRITER_TAKEOVERS": os.environ.get("ATLAS_WRITER_TAKEOVERS", "off"),
        "ATLAS_DATA_DIR": folder or made.name,
    }
    patches: list[Any] = [
        patch.dict(os.environ, environment),
        patch.object(code_mode, "execution_broker", return_value=broker),
        patch.object(code_mode, "WorkExecution", return_value=execution),
        patch.object(examiner_turn, "_complete", gateway(outcome, judge, cut)),
        patch.object(code_mode.CodeModel, "connect", AsyncMock(return_value=model)),
        patch.object(code_tools.WorkTools, "execute", execute),
        patch.object(ProjectPublisher, "publish", publish),
        patch.object(code_tools, "wait_for_approval", unanswered),
        patch.object(waiting_changes, "LOOK_SECONDS", 0.0),
    ]
    if stop:
        patches.append(patch.object(code_mode, "execute_turn", side_effect=stopped))
    with unittest.TestCase().assertLogs("services.orchestrator", "WARNING") as logs:
        for entered in patches:
            entered.start()
        try:
            try:
                await code_mode.process_work(
                    request,
                    outcome.item,
                    subject="editor",
                    org_id=ORG,
                    project_id=PROJECT,
                    session_id=SESSION,
                )
            except asyncio.CancelledError:
                if stop != "cancelled":
                    raise
            await examiner_turn.idle()
            outcome.stored = examiner_store.results()
        finally:
            for entered in reversed(patches):
                entered.stop()
            made.cleanup()
    for line in logs.output:
        start = line.find("{")
        if start >= 0:
            try:
                event = json.loads(line[start:])
            except ValueError:
                continue
            if str(event.get("event", "")).startswith("examiner"):
                outcome.events.append(event)
    return outcome


def said(text: str = "The file is updated.") -> Turn:
    return Turn(text)


class CurrentVersionTests(unittest.IsolatedAsyncioTestCase):
    """Behind the chat: a version that breaks what the last turn proved does
    not take the place of the one that was proven."""

    async def second_turn(self, *july: int, chat: bool = True) -> Outcome:
        """A first turn delivers a proven workbook; the next one publishes
        these versions of it, one after each examination."""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        first = await run_turn(
            "govern",
            [Turn("", (REVISE,)), said()],
            project={BOOK: workbook(600)},
            revisions=[workbook(650)],
            answers=["allowed"],
            folder=folder.name,
            chat=chat,
        )
        self.assertEqual(first.stored[0]["state"], "proven")
        self.assertEqual(first.world.project[BOOK], workbook(650))
        script = [turn for _ in july for turn in (Turn("", (REVISE,)), said())]
        return await run_turn(
            "govern",
            [*script, *([said()] * 4)],
            project=dict(first.world.project),
            revisions=[workbook(value) for value in july],
            # Behind the chat the approval is given; a project waits for the person.
            answers=["allowed" if chat else "waiting"],
            folder=folder.name,
            chat=chat,
        )

    async def test_the_proven_version_stays_and_the_answer_says_it(self) -> None:
        outcome = await self.second_turn(605)
        self.assertEqual(outcome.world.project[BOOK], workbook(650))
        self.assertEqual(outcome.world.published, [])
        self.assertIn("no longer meets what was already verified", outcome.item.reponse)
        self.assertIn("ask Atlas to correct it", outcome.item.reponse)

    async def test_a_corrected_version_takes_its_place(self) -> None:
        outcome = await self.second_turn(605, 650650)
        self.assertEqual(
            [(name, revised) for name, _, revised in outcome.world.published],
            [(BOOK, True)],
        )
        self.assertEqual(outcome.world.project[BOOK], workbook(650650))
        self.assertNotIn("Not applied", outcome.item.reponse)

    async def test_a_change_the_turn_undoes_leaves_the_file_as_it_is(self) -> None:
        # Back to the bytes the project holds: no version to write, and the one
        # that broke what was proven is no longer proposed.
        outcome = await self.second_turn(605, 650)
        self.assertEqual(outcome.world.published, [])
        self.assertEqual(outcome.world.project[BOOK], workbook(650))
        self.assertNotIn("Not applied", outcome.item.reponse)
        self.assertNotIn("no longer meets", outcome.item.reponse)

    async def test_a_version_that_meets_the_checks_is_applied(self) -> None:
        # Another amount in the same workbook, what was proven still there.
        outcome = await self.second_turn(650650)
        self.assertEqual(outcome.world.project[BOOK], workbook(650650))
        self.assertNotIn("no longer meets", outcome.item.reponse)

    async def test_in_a_project_the_card_says_it(self) -> None:
        outcome = await self.second_turn(605, chat=False)
        self.assertEqual(outcome.world.project[BOOK], workbook(650))
        (approval,) = outcome.world.proposals.items
        self.assertTrue(approval["open_checks"][0]["met_before"])


class WorkbookTests(unittest.IsolatedAsyncioTestCase):
    """A workbook the person already has, published again with one value
    changed: the overwrite needs the person's approval."""

    project = {BOOK: workbook(600)}

    async def test_shadow_examines_the_version_the_person_did_not_approve(
        self,
    ) -> None:
        script = [Turn("", (REVISE,)), said()]
        runs = {}
        for setting in ("off", "shadow"):
            runs[setting] = await run_turn(
                setting,
                list(script),
                project=dict(self.project),
                revisions=[workbook(650)],
                answers=["expired"],
            )
        off, shadow = runs["off"], runs["shadow"]
        # Nothing the person gets changes: the same answer, state and
        # conversation with the writer, the same single approval asked when
        # the file was published, and the project file left as it was.
        self.assertEqual(off.item.reponse.encode(), shadow.item.reponse.encode())
        self.assertEqual(off.item.state, shadow.item.state)
        self.assertEqual(off.item.steps, shadow.item.steps)
        self.assertEqual(
            json.dumps(off.rounds, sort_keys=True),
            json.dumps(shadow.rounds, sort_keys=True),
        )
        for outcome in (off, shadow):
            self.assertEqual(len(outcome.world.approvals), 1)
            self.assertEqual(outcome.world.published, [])
            self.assertEqual(outcome.world.project[BOOK], workbook(600))
        self.assertEqual(off.payloads, [])
        self.assertIn("is proposed", json.dumps(shadow.rounds[1]))
        # The examiner read the bytes the turn wanted to write, and says how
        # the change stands: never "nothing delivered".
        (stored,) = shadow.stored
        self.assertEqual((stored["state"], stored["reason"]), ("proven", ""))
        self.assertEqual(stored["files"], 1)
        (observation,) = shadow.observed()
        self.assertIn("WORKBOOK subsidies.xlsx", observation)
        self.assertIn("650", observation)
        self.assertIn(
            "- subsidies.xlsx: changed version of an existing project file, "
            "awaiting the person's approval: the project file is unchanged",
            observation,
        )

    async def test_shadow_examines_an_approved_version_as_applied(self) -> None:
        shadow = await run_turn(
            "shadow",
            [Turn("", (REVISE,)), said()],
            project=dict(self.project),
            revisions=[workbook(650)],
            answers=["allowed"],
        )
        self.assertEqual(shadow.world.project[BOOK], workbook(650))
        (observation,) = shadow.observed()
        self.assertIn(
            "- subsidies.xlsx: changed version of an existing project file, "
            "applied to the project",
            observation,
        )
        self.assertEqual(shadow.stored[0]["state"], "proven")

    async def test_govern_asks_the_approval_once_for_the_examined_bytes(
        self,
    ) -> None:
        outcome = await run_turn(
            "govern",
            [Turn("", (REVISE,)), said(), Turn("", (REVISE,)), said("Corrected.")],
            project=dict(self.project),
            revisions=[workbook(605), workbook(650)],
            answers=["allowed"],
        )
        # The first version was held, examined and handed back; nobody was
        # asked to approve it.
        answered = [m for m in outcome.rounds[1] if m["role"] == "tool"]
        held = json.loads(answered[-1]["content"])
        self.assertEqual(held["proposed"], {"path": BOOK})
        self.assertIn("awaits their approval", held["note"])
        first, second = outcome.observed()
        self.assertIn("605", first)
        self.assertIn("examined before the person is asked to approve it", first)
        handed = outcome.rounds[2][-1]["content"]
        self.assertIn(RAISED, handed)
        self.assertIn("publish the repaired version again under the same path", handed)
        self.assertIn("650", second)
        # One approval, asked when the work was over, for the repaired bytes;
        # the person allowed it and the project holds that version.
        (approval,) = outcome.world.approvals
        self.assertEqual(approval["effects"]["sha256"], digest(workbook(650)))
        self.assertEqual(approval["effects"]["path"], BOOK)
        self.assertEqual(outcome.world.posted, [(BOOK, workbook(650))])
        self.assertEqual(outcome.world.project[BOOK], workbook(650))
        self.assertEqual(
            (outcome.item.state, outcome.world.terminal), ("done", "completed")
        )
        self.assertEqual(len(outcome.calls(examiner.GRADE_SYS)), 2)
        text = outcome.item.reponse
        self.assertIn("2 of 2 proven", text)
        self.assertNotIn("Not applied to the project", text)
        (stored,) = outcome.stored
        self.assertEqual(stored["state"], "proven")
        self.assertEqual(
            [(entry["name"], entry["state"]) for entry in stored["delivered"]],
            [(BOOK, "applied")],
        )

    async def test_a_change_the_person_does_not_approve_is_said_not_applied(
        self,
    ) -> None:
        outcome = await run_turn(
            "govern",
            [Turn("", (REVISE,)), said()],
            project=dict(self.project),
            revisions=[workbook(650)],
            answers=["denied"],
        )
        self.assertEqual(outcome.world.project[BOOK], workbook(600))
        self.assertEqual(outcome.world.published, [])
        # The change is right, and it is not in the project: both are said,
        # from the approval itself, whatever the writer wrote.
        self.assertEqual(
            (outcome.item.state, outcome.world.terminal), ("done", "completed")
        )
        given = outcome.reply()
        self.assertEqual(given["draft"], "The file is updated.")
        self.assertEqual(
            given["changes_not_applied_to_the_project"],
            [{"file": BOOK, "why": "denied"}],
        )
        self.assertNotIn("changes_awaiting_the_persons_approval", given)
        text = outcome.item.reponse
        self.assertTrue(text.startswith("Evidence reply."))
        self.assertIn("2 of 2 proven", text)
        (line,) = [line for line in text.split("\n") if "subsidies.xlsx" in line]
        self.assertTrue(line.startswith("Not saved: "), line)
        self.assertIn("This change was declined; the project file is unchanged.", line)
        (stored,) = outcome.stored
        self.assertEqual(
            stored["delivered"],
            [{"name": BOOK, "state": "not_applied", "reason": "denied"}],
        )

    async def test_the_block_names_what_awaits_approval_in_the_persons_language(
        self,
    ) -> None:
        outcome = await run_turn(
            "govern",
            [Turn("", (REVISE,)), said("Le fichier est à jour.")],
            project=dict(self.project),
            revisions=[workbook(650)],
            answers=["waiting"],
            asked=ASKED_FR,
            lang="fr",
        )
        self.assertEqual(outcome.world.project[BOOK], workbook(600))
        given = outcome.reply()
        self.assertEqual(given["changes_awaiting_the_persons_approval"], [BOOK])
        self.assertNotIn("changes_not_applied_to_the_project", given)
        lines = outcome.item.reponse.split("\n")
        (line,) = [line for line in lines if "subsidies.xlsx" in line]
        self.assertTrue(line.startswith("Proposé : "), line)
        self.assertIn("attend votre approbation", line)
        self.assertEqual(
            outcome.stored[0]["delivered"][0]["state"], "awaiting_approval"
        )
        # The next turn of the session is told that the change is not applied.
        state = examiner_govern.state_of_work(outcome.stored[0])
        self.assertIn('"changes_not_applied_to_the_project_files"', state)

    async def test_a_changed_file_and_a_new_one_are_both_examined(self) -> None:
        outcome = await run_turn(
            "govern",
            [Turn("", (REVISE, NEW_NOTE)), said()],
            project=dict(self.project),
            revisions=[workbook(650)],
            answers=["allowed"],
        )
        (observation,) = outcome.observed()
        self.assertIn(
            "DELIVERED: 2 file(s): ['note.md', 'subsidies.xlsx']", observation
        )
        self.assertIn("- note.md: new file", observation)
        self.assertIn("- subsidies.xlsx: changed version", observation)
        self.assertIn("WORKBOOK subsidies.xlsx", observation)
        self.assertIn("The subsidy is 650 from July", observation)
        self.assertEqual(outcome.reply()["delivered_files"], ["note.md", BOOK])
        self.assertEqual(
            sorted(entry["name"] for entry in outcome.stored[0]["delivered"]),
            ["note.md", BOOK],
        )
        self.assertEqual(len(outcome.calls(examiner.GRADE_SYS)), 1)

    async def test_off_asks_the_approval_when_the_file_is_published(self) -> None:
        outcome = await run_turn(
            "off",
            [Turn("", (REVISE,)), said()],
            project=dict(self.project),
            revisions=[workbook(650)],
            answers=["allowed"],
        )
        # Proposed inside the publication, and accepted while the turn looks.
        published = json.loads(outcome.rounds[1][-1]["content"])
        self.assertEqual(published["proposed"], {"path": BOOK})
        self.assertEqual(len(outcome.world.approvals), 1)
        self.assertEqual(outcome.world.posted, [(BOOK, workbook(650))])
        self.assertEqual((outcome.payloads, outcome.stored), ([], []))
        self.assertNotIn("Checked against the request", outcome.item.reponse)


class InPlaceTests(unittest.IsolatedAsyncioTestCase):
    """A project file edited in the workspace: its overwrite is asked when
    the turn ends."""

    project = {SETTINGS: OLD}

    async def test_a_failed_change_goes_back_and_the_approval_is_for_the_repair(
        self,
    ) -> None:
        outcome = await run_turn(
            "govern",
            [Turn("", (EDIT,)), said(), Turn("", (EDIT,)), said("Corrected.")],
            project=dict(self.project),
            edits=[WRONG, RIGHT],
            answers=["allowed"],
        )
        first, second = outcome.observed()
        self.assertIn("july: 605", first)
        self.assertIn(
            "- subsidy.yaml: changed version of an existing project file", first
        )
        self.assertIn("july: 650", second)
        handed = outcome.rounds[2][-1]["content"]
        self.assertIn(RAISED, handed)
        self.assertIn(
            f"project file changed in the workspace at {FOLDER}/{SETTINGS}", handed
        )
        # Nothing was asked while the work went on: one approval, for the
        # repaired bytes, and that version is the project's.
        (approval,) = outcome.world.approvals
        self.assertEqual(approval["effects"]["sha256"], digest(RIGHT))
        self.assertEqual(approval["effects"]["size_bytes"], len(RIGHT))
        self.assertEqual(outcome.world.posted, [(SETTINGS, RIGHT)])
        self.assertEqual(
            (outcome.item.state, outcome.world.terminal), ("done", "completed")
        )
        # The version the loop ended on is the one the save applied: it is
        # not examined a third time.
        self.assertEqual(len(outcome.calls(examiner.GRADE_SYS)), 2)
        self.assertIn("2 of 2 proven", outcome.item.reponse)
        (stored,) = outcome.stored
        self.assertEqual(
            stored["delivered"], [{"name": SETTINGS, "state": "applied", "reason": ""}]
        )
        self.assertEqual(stored["repairs"], 1)

    async def test_shadow_examines_the_change_and_leaves_the_turn_as_it_was(
        self,
    ) -> None:
        script = [Turn("", (EDIT,)), said()]
        off = await run_turn(
            "off",
            list(script),
            project=dict(self.project),
            edits=[RIGHT],
            answers=["expired"],
        )
        shadow = await run_turn(
            "shadow",
            list(script),
            project=dict(self.project),
            edits=[RIGHT],
            answers=["expired"],
        )
        self.assertEqual(off.item.reponse.encode(), shadow.item.reponse.encode())
        self.assertIn(SETTINGS, off.item.reponse)
        self.assertEqual(off.item.state, shadow.item.state)
        self.assertEqual(len(off.world.approvals), len(shadow.world.approvals))
        self.assertEqual(shadow.world.posted, [])
        (stored,) = shadow.stored
        self.assertEqual((stored["state"], stored["files"]), ("proven", 1))
        self.assertIn("awaiting the person's approval", shadow.observed()[0])

    async def test_a_worse_repair_is_not_what_the_person_is_asked_to_approve(
        self,
    ) -> None:
        again = Call(
            "e3", "edit_file", json.dumps({"path": FOLDER + "/" + SETTINGS, "n": 3})
        )
        outcome = await run_turn(
            "govern",
            [
                Turn("", (EDIT,)),
                said(),
                Turn("", (EDIT,)),
                said(),
                Turn("", (again,)),
                said("Shorter."),
            ],
            project=dict(self.project),
            # The first change keeps the earlier months and misses the amount:
            # one critical check of two. Its repair loses the earlier months,
            # and for this judge nothing holds without them; what it broke
            # goes back once, and the next change is no better.
            edits=[WRONG, LOST, LOST + b"\n"],
            judge=lambda text: {
                "C1": "proven"
                if "january: 600" in text and "650" in text
                else "failed",
                "C2": "proven" if "january: 600" in text else "failed",
            },
            answers=["allowed"],
        )
        # The earlier version is written back where the save reads it, and it
        # is the one the person is asked to approve.
        self.assertEqual(outcome.world.written, [FOLDER + "/" + SETTINGS])
        (approval,) = outcome.world.approvals
        self.assertEqual(approval["effects"]["sha256"], digest(WRONG))
        self.assertEqual(outcome.world.posted, [(SETTINGS, WRONG)])
        self.assertIn(
            "The earlier version of subsidy.yaml was kept", outcome.item.reponse
        )
        self.assertEqual(outcome.stored[0]["restored"], [SETTINGS])
        self.assertEqual(outcome.stored[0]["regressions_sent_back"], ["C2"])
        self.assertEqual(len(outcome.calls(examiner.GRADE_SYS)), 3)

    async def test_a_stopped_turn_is_examined_then_asks_for_its_change(self) -> None:
        outcome = await run_turn(
            "govern",
            [Turn("", (EDIT,))],
            project=dict(self.project),
            edits=[RIGHT],
            stop="tool_calls",
        )
        # What a limit stopped is examined on the bytes the turn leaves, then
        # the person is asked for them, once, as at the end of a finished turn.
        self.assertIn("july: 650", outcome.observed()[0])
        (approval,) = outcome.world.approvals
        self.assertEqual(approval["effects"]["sha256"], digest(RIGHT))
        self.assertEqual(outcome.world.posted, [(SETTINGS, RIGHT)])
        self.assertEqual(len(outcome.calls(examiner.GRADE_SYS)), 1)
        self.assertEqual(
            (outcome.item.state, outcome.world.terminal), ("done", "completed")
        )
        self.assertIn(
            "The work stopped before its end: the step limit was reached.",
            outcome.item.reponse,
        )
        self.assertEqual(
            outcome.stored[0]["delivered"],
            [{"name": SETTINGS, "state": "applied", "reason": ""}],
        )


class NewFileTests(unittest.IsolatedAsyncioTestCase):
    """A file the turn wrote in its workspace and never published: the end
    of the turn delivers it, so it is what the examiner reads."""

    async def test_what_the_save_will_deliver_is_examined_before_the_answer(
        self,
    ) -> None:
        outcome = await run_turn(
            "govern",
            [Turn("", (WRITE,)), said("Here is the summary.")],
            project={SETTINGS: OLD},
            edits=[SUMMARY],
        )
        # Nothing was published, and nothing is missing: the file in the
        # workspace is examined, and nobody is told that no file exists.
        (observation,) = outcome.observed()
        self.assertIn("summary.md", observation)
        self.assertIn("From July: 650", observation)
        self.assertNotIn("definition of done expects one", json.dumps(outcome.rounds))
        self.assertEqual(len(outcome.rounds), 2)
        # The save then delivers those bytes: one examination served both.
        self.assertEqual(outcome.world.published, [("summary.md", SUMMARY, False)])
        self.assertEqual(len(outcome.calls(examiner.GRADE_SYS)), 1)
        self.assertEqual(
            (outcome.item.state, outcome.world.terminal), ("done", "completed")
        )
        self.assertIn("2 of 2 proven", outcome.item.reponse)
        self.assertEqual(outcome.stored[0]["delivered"][0]["name"], "summary.md")

    async def test_a_new_file_that_fails_goes_back_before_it_is_saved(self) -> None:
        wrong = SUMMARY.replace(b"650", b"605")
        outcome = await run_turn(
            "govern",
            [Turn("", (WRITE,)), said(), Turn("", (WRITE,)), said("Corrected.")],
            project={SETTINGS: OLD},
            edits=[wrong, SUMMARY],
        )
        handed = outcome.rounds[2][-1]["content"]
        self.assertIn(RAISED, handed)
        self.assertIn(f"file written in the workspace at {FOLDER}/summary.md", handed)
        # Only the repaired file reaches the project.
        self.assertEqual(outcome.world.published, [("summary.md", SUMMARY, False)])
        self.assertEqual(outcome.stored[0]["state"], "proven")
        self.assertEqual(len(outcome.calls(examiner.GRADE_SYS)), 2)


class LostFileTests(unittest.IsolatedAsyncioTestCase):
    """A repair that leaves the turn without a file it had: the version the
    examiner read before it is what the person receives."""

    # The writer wrote a summary that misses one check, was asked to repair
    # it, took the file out of its workspace and wrote nothing in its place.
    script = [Turn("", (WRITE,)), said(), Turn("", (REMOVE,)), *[said("Removed.")] * 6]

    async def test_a_file_the_last_version_no_longer_has_is_published_again(
        self,
    ) -> None:
        outcome = await run_turn(
            "govern", list(self.script), project={SETTINGS: OLD}, edits=[MISSED]
        )
        # Nothing was in the workspace for the save; the examined summary is
        # published again, with the preview the save would have made of it.
        self.assertEqual(outcome.world.published, [("summary.md", MISSED, False)])
        self.assertEqual(outcome.world.previews, {"summary.md": MISSED})
        (stored,) = outcome.stored
        self.assertEqual(
            (stored["restored"], stored["not_restored"]), (["summary.md"], [])
        )
        self.assertEqual([file["name"] for file in stored["delivered"]], ["summary.md"])
        # The turn reports the verdicts of the version put back, never that
        # nothing was delivered.
        self.assertEqual((stored["state"], stored["reason"]), ("failed", ""))
        self.assertEqual(
            {verdict["id"]: verdict["status"] for verdict in stored["verdicts"]},
            {"C1": "failed", "C2": "proven"},
        )
        self.assertEqual(stored["reported"], "delivered_with_open_checks")
        self.assertEqual(
            (outcome.item.state, outcome.world.terminal), ("done", "completed")
        )
        given = outcome.reply()
        self.assertEqual(given["delivered_files"], ["summary.md"])
        self.assertEqual(given["the_person_receives"], "files")
        self.assertEqual(given["earlier_version_put_back_for"], ["summary.md"])
        self.assertIn("1 of 2 proven, 1 failed, 0 not verified", outcome.item.reponse)
        self.assertIn(
            "The earlier version of summary.md was kept", outcome.item.reponse
        )

    async def test_a_lost_file_that_proved_nothing_is_still_delivered(self) -> None:
        draft = b"# Subsidy\n\nThe amounts are still to be written.\n"
        outcome = await run_turn(
            "govern", list(self.script), project={SETTINGS: OLD}, edits=[draft]
        )
        # No check was proven by it, and it is a file the examiner read:
        # the person receives it with its failures, not nothing.
        self.assertEqual(outcome.world.published, [("summary.md", draft, False)])
        (stored,) = outcome.stored
        self.assertEqual(stored["restored"], ["summary.md"])
        self.assertEqual((stored["state"], stored["reason"]), ("failed", ""))
        self.assertEqual(
            (outcome.item.state, outcome.world.terminal), ("done", "completed")
        )
        self.assertIn("0 of 2 proven, 2 failed, 0 not verified", outcome.item.reponse)

    async def test_a_lost_file_that_cannot_be_published_again_is_said(self) -> None:
        async def refused(self: Any, tools: Any, file: Any, seconds: float) -> None:
            raise ValueError("version_not_approved")

        with patch.object(examiner_govern.Governed, "_publish_again", refused):
            outcome = await run_turn(
                "govern", list(self.script), project={SETTINGS: OLD}, edits=[MISSED]
            )
        # As before: nothing is delivered, and the record and the person are
        # told that the better version could not be put back.
        self.assertEqual(outcome.world.published, [])
        (stored,) = outcome.stored
        self.assertEqual(
            (stored["state"], stored["reason"]), ("failed", "nothing_delivered")
        )
        self.assertEqual(
            (stored["restored"], stored["not_restored"]), ([], ["summary.md"])
        )
        self.assertEqual(stored["delivered"], [])
        self.assertIn("restore:ValueError", stored["could_not_run"])
        self.assertEqual(
            (outcome.item.state, outcome.world.terminal), ("failed", "failed")
        )
        self.assertIn(
            "An earlier version of summary.md passed more points and could not "
            "be put back.",
            outcome.item.reponse,
        )

    async def test_a_change_of_a_file_the_person_has_is_not_published_again(
        self,
    ) -> None:
        asked_again: list[str] = []

        async def recorded(self: Any, tools: Any, file: Any, seconds: float) -> None:
            asked_again.append(file.name)

        with patch.object(examiner_govern.Governed, "_publish_again", recorded):
            outcome = await run_turn(
                "govern",
                [
                    Turn("", (EDIT,)),
                    said(),
                    Turn("", (REVERT,)),
                    *[said("Undone.")] * 6,
                ],
                project={SETTINGS: OLD},
                # The change misses the amount; its repair puts the file back
                # as the project holds it: no change is left.
                edits=[WRONG, OLD],
            )
        # A changed version of a file the person already has is never
        # published after the save without the approval asked for its bytes.
        self.assertEqual(asked_again, [])
        self.assertEqual(
            (outcome.world.published, outcome.world.posted, outcome.world.approvals),
            ([], [], []),
        )
        self.assertEqual(outcome.world.project[SETTINGS], OLD)
        (stored,) = outcome.stored
        self.assertEqual((stored["restored"], stored["not_restored"]), ([], [SETTINGS]))
        self.assertEqual(stored["reason"], "nothing_delivered")

    async def test_a_file_a_worse_repair_dropped_is_put_back_before_the_save(
        self,
    ) -> None:
        outcome = await run_turn(
            "govern",
            [
                Turn("", (WRITE, WRITE_APPENDIX)),
                said(),
                Turn("", (REMOVE,)),
                *[said("Shorter.")] * 6,
            ],
            project={SETTINGS: OLD},
            edits=[MISSED, APPENDIX],
            # The summary keeps the earlier months and misses the new amount;
            # the repair drops it and leaves the appendix alone, which proves
            # nothing.
            judge=lambda text: {
                "C1": "proven" if "650" in text else "failed",
                "C2": "proven" if "June: 600" in text else "failed",
            },
        )
        # The summary is published again before the save, which then saves
        # the appendix: both versions were examined, neither a third time.
        self.assertEqual(
            outcome.world.published,
            [("summary.md", MISSED, False), ("appendix.md", APPENDIX, False)],
        )
        self.assertEqual(len(outcome.calls(examiner.GRADE_SYS)), 2)
        (stored,) = outcome.stored
        self.assertEqual(
            (stored["restored"], stored["not_restored"]), (["summary.md"], [])
        )
        self.assertEqual(
            {verdict["id"]: verdict["status"] for verdict in stored["verdicts"]},
            {"C1": "failed", "C2": "proven"},
        )
        self.assertEqual(
            sorted(file["name"] for file in stored["delivered"]),
            ["appendix.md", "summary.md"],
        )
        self.assertIn(
            "The earlier version of summary.md was kept", outcome.item.reponse
        )


class PartsTests(unittest.IsolatedAsyncioTestCase):
    async def test_reading_the_changes_saves_and_asks_nothing(self) -> None:
        world = World({SETTINGS: OLD, "notes.md": b"# Notes\n"})
        world.workspace[FOLDER + "/" + SETTINGS] = RIGHT
        world.workspace[FOLDER + "/new.md"] = b"# New\n"
        execution = Mock(session=world.session)
        execution.broker.public = AsyncMock(side_effect=world.public)
        execution.broker.call = AsyncMock(side_effect=world.call)
        execution.broker.project = PROJECT
        tools = Mock(deliverables=[], numbered_copies=False, use_evidence=None)
        with patch.dict(os.environ, {"ATLAS_WORK_SAVE": "1"}):
            changes = await work_save.changed_files(
                execution, space(world), tools, world.session["base_file_versions"]
            )
            self.assertEqual(changes, [(FOLDER + "/" + SETTINGS, SETTINGS, RIGHT)])
        with patch.dict(os.environ, {"ATLAS_WORK_SAVE": "0"}):
            self.assertEqual(
                await work_save.changed_files(
                    execution, space(world), tools, world.session["base_file_versions"]
                ),
                [],
            )
        self.assertEqual((world.approvals, world.posted, world.published), ([], [], []))
        self.assertEqual(tools.deliverables, [])

    def test_an_approval_can_be_answered_only_until_it_expires(self) -> None:
        now = datetime.now(timezone.utc)
        alive = {"expires_at": (now + timedelta(seconds=60)).isoformat()}
        over = {"expires_at": (now - timedelta(seconds=1)).isoformat()}
        self.assertTrue(work_save.approval_pending(alive, "expired"))
        self.assertFalse(work_save.approval_pending(over, "expired"))
        self.assertFalse(work_save.approval_pending(alive, "denied"))
        self.assertFalse(work_save.approval_pending(None, "expired"))
        self.assertFalse(work_save.approval_pending({"expires_at": "soon"}, "expired"))

    def test_the_observation_says_how_each_file_stands_only_for_changes(
        self,
    ) -> None:
        described = examiner.FileObservation("a.md", "file", "TEXT FILE a.md")
        plain = examiner.Observation(files=[described], names=["a.md"])
        self.assertEqual(
            plain.text(), "DELIVERED: 1 file(s): ['a.md']\n\nTEXT FILE a.md"
        )
        mixed = examiner.Observation(
            files=[described],
            names=["a.md", "b.md", "c.md", "d.md"],
            states={"b.md": "awaiting_approval", "c.md": "applied", "d.md": "proposed"},
        )
        text = mixed.text()
        self.assertIn("- a.md: new file", text)
        self.assertIn(
            "- b.md: changed version of an existing project file, awaiting", text
        )
        self.assertIn(
            "- c.md: changed version of an existing project file, applied", text
        )
        self.assertIn(
            "- d.md: changed version of an existing project file, examined", text
        )


if __name__ == "__main__":
    unittest.main()
