"""Step 1 of unified chat: a plain chat that needs development escalates to Work.

Behind ATLAS_CHAT_WORK=1 (default off), a coding request in a chat without a
project creates a hidden personal "Chats" scratch project (once per user) and a
Work session bound to the conversation, then runs the turn through process_work,
streaming its events into the chat like the project UI does. The turn gets the
same Work time as in a project (ATLAS_CHAT_WORK_FULL_TIME, default on): the chat
stream's deadline moves to the Work limit plus the time the chat needs to close
the turn, and Work ends before it, so the turn closes with its answer or its
explanation instead of a cut stream.
"""

from __future__ import annotations

import asyncio
import re
import logging
import os
from collections.abc import Sequence
from typing import Any
from uuid import uuid4

import aiohttp

from packages.work_intent import continues_work, work_reason
from services.orchestrator.chat_pipeline import retrieval_url
from services.orchestrator.chat_schema import ChatMessage, ChatRequest, ROUTED_SECONDS
from services.orchestrator.interactions import Interaction

logger = logging.getLogger(__name__)

SCRATCH_PROJECT_NAME = "Chats"
SCRATCH_PROJECT_HIDDEN = True
# Kept from the chat deadline for Work's cleanup and for the explanation of a
# stopped turn to be written and streamed before the chat stream is cut.
CHAT_ANSWER_SECONDS = 25.0
# A Work run the model service stopped is run once more when the turn still
# has this much time for Work; otherwise the stop is said with its reason.
PROVIDER_RETRY_SECONDS = 90.0


def full_time_enabled() -> bool:
    """A file or a run asked in a chat gets the Work time of a project.

    With the chat's 300 s allowance, Work behind a chat had about 273 s where a
    project turn has its session ceiling (900 s on staging): under load each
    tool call took 6 to 17 s, and decks stopped on the time limit with three of
    five planned steps done (staging 2026-12-26). Off: the 300 s allowance.
    """
    return os.environ.get("ATLAS_CHAT_WORK_FULL_TIME", "1") != "0"


def work_allowance(routed: Any) -> tuple[float, float | None]:
    """The chat deadline of a turn Work answers behind the chat, and the routed
    skill's own Work time (None: the skill sets no limit of its own).

    The deadline holds the Work limit (ATLAS_CODE_WALL_SECONDS, which the
    session ceiling may lower) and the time the chat keeps to close the turn.
    A skill that names no time imposes none: reading its missing time as 0 s
    gave every spreadsheet asked in a chat a 0 s Work turn that stopped at
    once (staging 2026-12-26, four of four).
    """
    # Work's own limit, as code_mode.settings reads it (without building and
    # checking the whole set of limits, which needs the Work gate).
    work_seconds = float(os.environ.get("ATLAS_CODE_WALL_SECONDS", "1200"))
    total = (
        max(ROUTED_SECONDS, work_seconds + CHAT_ANSWER_SECONDS)
        if full_time_enabled()
        else ROUTED_SECONDS
    )
    skill_seconds: float | None = None
    if routed is not None and routed.skill is not None:
        from packages.skills import builtin_by_name

        skill = builtin_by_name(routed.skill)
        if skill is not None and skill.runs == "work" and skill.max_seconds:
            skill_seconds = float(skill.max_seconds)
            total = max(total, ROUTED_SECONDS + skill_seconds)
    return total, skill_seconds


def work_time_limit() -> float | None:
    """The Work time limit of a turn run behind the chat, or None without a deadline.

    The chat stream has its own deadline (work_allowance), set when the turn is
    handed to Work. Work stopped by the chat deadline never reached its own
    limit, and the person got a timeout and no answer (staging 2026-11-12, a Go
    function with tests on a runner without Go): Work ends this margin before it.
    """
    from services.orchestrator.deadline import remaining

    left = remaining()
    return None if left is None else max(0.0, left - CHAT_ANSWER_SECONDS)


# Said to the chat that answers a turn whose Work run stopped. The model
# behind the chat sees only its own tools: on staging (-187) it answered
# "no tools to create or send files are available in this session" for a
# file the service delivers. In the person's language by the chat's own rule.
WORK_STOPPED = (
    "\n\nThis turn was first given to the assistant's Work mode, which makes "
    "real files and runs code; that run stopped before it finished. Answer "
    "with the requested content itself, complete. Say in one short sentence "
    "that the file or run could not be finished this time and that the person "
    "can ask again to retry. Never say that you have no tools, that tools are "
    "missing in this session, or that you cannot create, send or attach files "
    "or run code: the assistant can, this run did not finish."
)


# Set on the Work request by process_work (code_mode.py): the files the turn
# has published so far, the same list as it grows.
DELIVERABLES_KEY = "work_deliverables"


def published_links(scoped: ChatRequest, org: str, project: str) -> str:
    """The links of the files a Work turn published, whatever ended it.

    The turn's own answer carries them when it ends normally; a turn stopped by
    the time limit, the budget or an exception after a publication lost them,
    and the person was told the work did not complete with no link to a file
    that was saved.
    """
    from uuid import UUID

    from services.orchestrator.file_results import project_deliverable_links

    receipts = scoped.__dict__.get(DELIVERABLES_KEY) or []
    links: list[str] = []
    for receipt in receipts:
        try:
            links.append(
                project_deliverable_links(
                    receipt, str(UUID(org)), str(UUID(project)), scoped.lang
                )
            )
        except (KeyError, ValueError):
            # Only verified routes of this project reach the answer.
            continue
    return "\n\n".join(dict.fromkeys(link for link in links if link))


def work_stopped_instruction(request: Any) -> str:
    """The system text of a chat answer after a stopped Work run, else empty."""
    return WORK_STOPPED if request.__dict__.get("work_stopped") else ""


def chat_work_enabled() -> bool:
    return os.environ.get("ATLAS_CHAT_WORK") == "1"


def work_gate_open() -> bool:
    from services.orchestrator.code_ui import project_mode
    from services.orchestrator.code_workspace import work_enabled

    return project_mode() and work_enabled()


def eligible(request: ChatRequest) -> bool:
    """A plain chat turn that may reach Work: no project, no code mode."""
    if not chat_work_enabled() or not work_gate_open():
        return False
    if request.project_id is not None or request.org_id is not None:
        return False
    if request.code_mode or request.project_action != "chat":
        return False
    # An upload known by its tag alone: Work has no bytes of it to start from.
    if request.continuation or (request.has_attachments and not request.documents):
        return False
    # The interface sends its own tasks (title, tags, suggestions) through the
    # same endpoint, quoting the conversation: they are never the user's request.
    if request.user_text.lstrip().startswith("### Task:"):
        return False
    return not any(message.images for message in request.messages)


def should_escalate(request: ChatRequest) -> bool:
    """Routing decision for a first turn: the request itself needs Work."""
    if not eligible(request):
        return False
    from services.orchestrator.request_router import decision, settle

    if (routed := decision(request)) is not None:
        settled = settle(request.user_text, routed)
        return settled is not None and settled.work
    from packages.deferred_intent import creation_deferred

    if creation_deferred(request.user_text):
        return False
    history = [
        {"role": message.role, "content": message.text}
        for message in request.messages[:-1]
    ]
    return work_reason(request.user_text, history) is not None


async def _identity(client: aiohttp.ClientSession, subject: str) -> dict[str, Any]:
    from services.orchestrator.project_ui import broker_identity

    return await broker_identity(client, subject, None, None)


async def _public(
    client: aiohttp.ClientSession,
    subject: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    revision: object = None,
    form: tuple[bytes, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    from services.orchestrator.project_ui import bounded_json, broker_identity

    resolved = await broker_identity(client, subject, *(_org_project(path)))
    headers = {"X-Atlas-Project-Identity": str(resolved["identity"])}
    if method != "GET":
        # Every mutating project request carries its own idempotency key.
        headers["Idempotency-Key"] = str(uuid4())
    if revision is not None:
        headers["If-Match"] = f'"{revision}"'
    if form is not None:
        headers["Content-Type"] = form[1]
    async with client.request(
        method,
        retrieval_url() + path,
        json=body,
        data=None if form is None else form[0],
        headers=headers,
        allow_redirects=False,
    ) as reply:
        result = await bounded_json(reply)
        return reply.status, result


def _org_project(path: str) -> tuple[str | None, str | None]:
    parts = path.strip("/").split("/")
    if (
        len(parts) >= 2
        and parts[0] == "api"
        and parts[1] == "atlas"
        and parts[2] == "orgs"
    ):
        org = parts[3]
        project = parts[5] if len(parts) > 5 and parts[4] == "projects" else None
        return org, project
    return None, None


async def _find_scratch_project(
    client: aiohttp.ClientSession, subject: str, org: str
) -> str | None:
    # Hidden projects are excluded from the user listing, so the escalation
    # resolves the scratch project through its own scoped read.
    status, listing = await _public(
        client,
        subject,
        "GET",
        f"/api/atlas/orgs/{org}/projects?include_hidden=1",
    )
    if status != 200:
        return None
    for item in listing.get("items", []):
        if (
            isinstance(item, dict)
            and item.get("name") == SCRATCH_PROJECT_NAME
            and bool(item.get("hidden")) is SCRATCH_PROJECT_HIDDEN
        ):
            return str(item["id"])
    return None


async def _ensure_scratch_project(
    client: aiohttp.ClientSession, subject: str, org: str
) -> str:
    existing = await _find_scratch_project(client, subject, org)
    if existing is not None:
        return existing
    status, created = await _public(
        client,
        subject,
        "POST",
        f"/api/atlas/orgs/{org}/projects",
        {
            "name": SCRATCH_PROJECT_NAME,
            "instructions": "",
            "default_action": "work",
            "hidden": SCRATCH_PROJECT_HIDDEN,
        },
    )
    if status not in (200, 201) or not isinstance(created.get("id"), str):
        raise RuntimeError("scratch_project_unavailable")
    return str(created["id"])


async def _find_binding(
    client: aiohttp.ClientSession,
    subject: str,
    org: str,
    project: str,
    chat_conversation_id: str,
) -> dict[str, str] | None:
    status, bound = await _public(
        client,
        subject,
        "GET",
        f"/api/atlas/orgs/{org}/projects/{project}/conversations/chat-binding"
        f"?chat_conversation_id={chat_conversation_id}",
    )
    if status != 200 or not isinstance(bound.get("id"), str):
        return None
    binding = bound.get("chat_binding")
    if not isinstance(binding, dict):
        return None
    session_id = binding.get("work_session_id")
    if not isinstance(session_id, str):
        return None
    return {
        "conversation_id": str(bound["id"]),
        "work_session_id": session_id,
        "revision": str(bound.get("revision", 0)),
    }


async def _bind_conversation(
    client: aiohttp.ClientSession,
    subject: str,
    org: str,
    project: str,
    conversation_id: str,
    chat_conversation_id: str,
    work_session_id: str,
    revision: object,
) -> None:
    status, _ = await _public(
        client,
        subject,
        "PATCH",
        f"/api/atlas/orgs/{org}/projects/{project}/conversations/{conversation_id}",
        {
            "chat_binding": {
                "chat_conversation_id": chat_conversation_id,
                "work_session_id": work_session_id,
            }
        },
        revision=revision,
    )
    if status != 200:
        raise RuntimeError("scratch_binding_unavailable")


async def _create_conversation(
    client: aiohttp.ClientSession, subject: str, org: str, project: str, title: str
) -> tuple[str, object]:
    """A project conversation for this chat; returns its id and revision."""
    status, created = await _public(
        client,
        subject,
        "POST",
        f"/api/atlas/orgs/{org}/projects/{project}/conversations",
        {"title": title},
    )
    if status not in (200, 201) or not isinstance(created.get("id"), str):
        raise RuntimeError("scratch_conversation_unavailable")
    return str(created["id"]), created.get("revision", 0)


async def _ensure_work_session(
    client: aiohttp.ClientSession,
    subject: str,
    org: str,
    project: str,
    conversation_id: str,
    folders: Sequence[str] = (),
    files: Sequence[dict[str, str]] = (),
) -> str:
    status, session = await _public(
        client,
        subject,
        "POST",
        f"/api/atlas/orgs/{org}/projects/{project}/work-sessions",
        {
            "conversation_id": conversation_id,
            "folder_ids": list(folders),
            "base_versions": list(files),
        },
    )
    if status not in (200, 201) or not isinstance(session.get("id"), str):
        raise RuntimeError("work_session_unavailable")
    return str(session["id"])


async def _session_holds(
    client: aiohttp.ClientSession,
    subject: str,
    org: str,
    project: str,
    session: str,
    files: Sequence[dict[str, str]],
) -> bool:
    """Whether this session started from each of these files, as they stand."""
    status, value = await _public(
        client,
        subject,
        "GET",
        f"/api/atlas/orgs/{org}/projects/{project}/work-sessions/{session}",
    )
    held = value.get("base_file_versions") or [] if status == 200 else []
    return {(file["file_id"], file["version_id"]) for file in files} <= {
        (item["file_id"], item["version_id"]) for item in held
    }


_DELIVERED_KINDS = (
    ("docx", r"\bdocx\b|\bword\b", "Word document"),
    ("xlsx", r"\bxlsx\b|\bexcel\b", "Excel workbook"),
    ("pptx", r"\bpptx\b|\bpowerpoint\b", "PowerPoint presentation"),
    ("pdf", r"\bpdf\b", "PDF document"),
)


def delivered_file_hint(request: ChatRequest) -> str:
    """For a change request, name the kind of file this conversation delivered last.

    "Add a sentence and update the document" does not say Word again: without
    this the changed letter came back as a text file (staging 2026-11-10). The
    hint goes to Work only; the person never sees it.
    """
    for message in reversed(request.conversation_messages[:-1]):
        text = message.text.lower()
        for extension, pattern, name in _DELIVERED_KINDS:
            if re.search(pattern, text):
                return (
                    f"\n\n(This continues the {name} delivered earlier in this "
                    f"conversation: write the updated document in full and deliver "
                    f"it as a .{extension} file.)"
                )
    return ""


# Kinds the chat itself delivers: a pending machine setup does not capture them.
# A turn matched to a skill is not one of them: the skill is followed in Work.
_CHAT_KINDS = frozenset({"research", "drawing", "app", "file"})
# A reply to "run this command, then tell me" is short ("c'est fait", "done").
_SETUP_REPLY_CHARACTERS = 500


def machine_setup_pending(request: ChatRequest) -> bool:
    """The last answer asked the person to install the Atlas key on a machine.

    Then his next message ("done", "c'est fait", "ok j'ai collé la commande",
    or the error he got) belongs to that Work session, whatever its words.
    """
    from services.orchestrator.work_machine_tools import install_shown

    for message in reversed(request.conversation_messages[:-1]):
        if message.role == "assistant":
            return install_shown(message.text)
    return False


def machine_approval_pending(request: ChatRequest) -> dict[str, Any] | None:
    """The command the last answer asked the person to approve, if any."""
    from services.orchestrator.work_machine_tools import approval_shown

    for message in reversed(request.conversation_messages[:-1]):
        if message.role == "assistant":
            return approval_shown(message.text)
    return None


def machine_approval_hint(answer: dict[str, Any]) -> str:
    where = f" (cwd {answer['cwd']})" if answer["cwd"] != "." else ""
    if answer["allowed"]:
        return (
            "\n\n(Context for this turn: the user answered yes to running this "
            f"command on {answer['machine']}{where}: {answer['command']} . Call "
            "remote_run now with exactly that target, command and cwd, then continue "
            "the user's original request of this conversation.)"
        )
    return (
        "\n\n(Context for this turn: the user refused to run this command on "
        f"{answer['machine']}: {answer['command']} . Do not run it or anything doing "
        "the same. Continue the original request without it if you can, otherwise "
        "say what is left to do and end your turn.)"
    )


MACHINE_SETUP_HINT = (
    "\n\n(Context for this turn: the previous answer asked the user to install the "
    "Atlas key on one or more machines. If this message says it is done, call "
    "machine_verify for each of them, then continue the user's original request of "
    "this conversation without asking them to repeat it. If it reports an error, "
    "help with that error.)"
)


# Set on the request once the chat status said the workspace is being prepared.
_PREPARING_KEY = "work_preparing_announced"


async def _announce(request: ChatRequest, phase: str) -> None:
    """The chat status of the hand-over (work_progress.py): a phase name only."""
    from services.orchestrator.stream_client import sink_context

    if phase == "preparing":
        request.__dict__[_PREPARING_KEY] = True
    if sink := sink_context.get():
        await sink({"work_step": {"phase": phase}})


async def escalate_to_work(request: ChatRequest, item: Interaction) -> bool:
    """Create (once per user) the hidden scratch project and a Work session bound
    to this conversation, then run the turn through process_work. Returns True
    when the turn was handed to Work."""
    try:
        handed = await _escalate(request, item)
    finally:
        await _close_plan(request, item)
    if not handed and request.__dict__.pop(_PREPARING_KEY, False):
        # The chat answers by itself: the preparing status must not stay.
        await _announce(request, "declined")
    return handed


# Set on the request: the planning call (work_plan.py) and the outcome of the
# Work turn for its plan (True: delivered; False: stopped and explained).
_PLANNING_KEY = "work_planning"
_PLAN_OUTCOME_KEY = "work_plan_outcome"
# The Work request of the turn: its receipts (DELIVERABLES_KEY) tell the plan
# which files the person received, whatever tool or save delivered them.
_PLAN_WORK_KEY = "work_plan_request"


def _start_plan(request: ChatRequest, kind: str | None) -> None:
    """Ask for the plan while the workspace is being prepared (17 to 31 s for
    code on staging): it is on screen before Work's first step, and Work
    reads it when its instructions are built (work_plan.instruction)."""
    from services.orchestrator import work_estimates, work_plan

    plan = work_plan.current.get()
    if plan is None or plan.shown or plan.finished:
        return
    plan.route = work_estimates.route(kind)
    if kind == "remote":
        # Steps guessed before looking at the machine do not match the two or three
        # commands that do the work: finished work read "not done" (staging
        # 2026-12-17). The plan shown is then the one Work itself reports, if any.
        return
    history = [
        {"role": message.role, "content": message.text}
        for message in request.conversation_messages[:-1]
    ]

    async def planning() -> Any:
        cost = await work_plan.propose(plan, request.user_text, history)
        if plan.shown:
            plan.classify(
                await asyncio.to_thread(
                    work_estimates.remaining_month,
                    request.__dict__.get("daily_ledger"),
                    str(request.__dict__.get("daily_user") or ""),
                )
            )
        return cost

    request.__dict__[_PLANNING_KEY] = asyncio.create_task(planning())


async def _close_plan(request: ChatRequest, item: Interaction) -> None:
    """Finish the plan with the turn's outcome; count the planning call."""
    from decimal import Decimal

    from services.orchestrator import work_plan

    task = request.__dict__.pop(_PLANNING_KEY, None)
    if isinstance(task, asyncio.Task):
        if not task.done():
            task.cancel()
        else:
            cost = task.result() if not task.cancelled() else Decimal(0)
            if cost:
                item.cout_eur = float(Decimal(str(item.cout_eur)) + cost)
    scoped = request.__dict__.pop(_PLAN_WORK_KEY, None)
    plan = work_plan.current.get()
    if plan is None or plan.finished:
        return
    outcome = request.__dict__.pop(_PLAN_OUTCOME_KEY, None)
    if outcome is None:
        # Not handed to Work after all, or failed before an answer.
        plan.discard()
        return
    receipts = getattr(scoped, "__dict__", {}).get(DELIVERABLES_KEY) or []
    plan.delivered(
        [
            str(receipt.get("relative_path") or "")
            for receipt in receipts
            if isinstance(receipt, dict)
        ]
    )
    plan.finish(bool(outcome), item.cout_eur)


async def _escalate(request: ChatRequest, item: Interaction) -> bool:
    if not eligible(request):
        return False
    chat_conversation_id = str(getattr(request, "native_chat_id", "") or "") or None
    from services.orchestrator.request_router import decision

    routed = decision(request)
    reason: str | None
    if routed is not None:
        # The model decided (ATLAS_MODEL_ROUTER=1): a file, code to run or a
        # machine task goes to Work; a follow-up of another kind ("other") goes
        # back to a workspace this conversation already has; an answer, research,
        # drawing or app stays in the chat. Made from attached files, an app or a
        # drawing is Work's too: the chat reads what they say, it cannot use them.
        reason = (
            routed.kind
            if routed.work
            or (bool(request.documents) and routed.kind in {"app", "drawing"})
            else None
        )
        follow_up = reason is None and routed.follow_up and routed.kind == "other"
        # A changed file says which kind it was delivered as (see below).
        hint = routed.follow_up
    else:
        reason = work_reason(request.user_text)
        # A change or a rerun in a conversation that already reached Work goes back
        # to its workspace; anything else stays an ordinary chat turn.
        follow_up = reason is None and continues_work(request.user_text)
        hint = follow_up
    # The answer to "run this command, then tell me when it is done" goes back to
    # the Work session that showed it, which verifies and continues the task.
    setup = machine_setup_pending(request) and (
        routed.kind not in _CHAT_KINDS or routed.work
        if routed is not None
        else len(request.user_text.strip()) <= _SETUP_REPLY_CHARACTERS
    )
    if setup and reason is None:
        follow_up = True
    # A yes or no to a command the last answer asked about goes back to the
    # Work session that asked; the code reads the answer, never the model.
    approval = machine_approval_pending(request)
    if approval is not None:
        from services.orchestrator.work_machine_tools import consent

        allowed = consent(request.user_text)
        approval = None if allowed is None else dict(approval, allowed=allowed)
    if approval is not None and reason is None:
        follow_up = True
    if reason is None and not (follow_up and chat_conversation_id):
        return False
    # The same subject as the project interface, so the links to the produced
    # files open for the principal who asked. The budget identity (an interface
    subject = str(
        getattr(request, "_project_subject", None)
        or getattr(request, "artifact_owner", "")
        or ""
    ).strip()
    if not subject:
        logger.info(
            "chat_work_fallback conversation=%s reason=no_subject",
            request.conversation_id or "unknown",
        )
        return False
    # From here the setup (project, conversation, session, workspace and, for
    # code, the engine) takes seconds before Work reports its first step. The
    # plan is asked for at the same time, to be on screen before that step.
    _start_plan(request, reason or (routed.kind if routed is not None else None))
    await _announce(request, "preparing")
    try:
        async with aiohttp.ClientSession(
            trust_env=False, timeout=aiohttp.ClientTimeout(total=30)
        ) as client:
            identity = await _identity(client, subject)
            memberships = identity.get("memberships", [])
            if not memberships:
                logger.info(
                    "chat_work_fallback conversation=%s reason=no_organization",
                    chat_conversation_id or "unknown",
                )
                return False
            org = str(memberships[0]["org_id"])
            if follow_up:
                known = await _find_scratch_project(client, subject, org)
                bound = (
                    await _find_binding(
                        client, subject, org, known, str(chat_conversation_id)
                    )
                    if known is not None
                    else None
                )
                if bound is None:
                    return False
            project = await _ensure_scratch_project(client, subject, org)
            existing = (
                await _find_binding(client, subject, org, project, chat_conversation_id)
                if chat_conversation_id
                else None
            )
            folders: list[str] = []
            files: list[dict[str, str]] = []
            revision: object
            if existing is not None:
                bound_conversation, session_id, revision = (
                    existing["conversation_id"],
                    existing["work_session_id"],
                    existing.get("revision", 0),
                )
            else:
                title = " ".join(request.user_text.split())[:80] or "Chat"
                bound_conversation, revision = await _create_conversation(
                    client, subject, org, project, title
                )
                session_id = ""
            if request.documents:
                from services.orchestrator import chat_files

                folder, files = await chat_files.place(
                    client,
                    subject,
                    f"/api/atlas/orgs/{org}/projects/{project}",
                    bound_conversation,
                    request.documents,
                )
                folders = [folder]
                if session_id and not await _session_holds(
                    client, subject, org, project, session_id, files
                ):
                    # A file joined later: the next turns start from it too.
                    session_id = ""
            if not session_id:
                session_id = await _ensure_work_session(
                    client, subject, org, project, bound_conversation, folders, files
                )
                if chat_conversation_id:
                    await _bind_conversation(
                        client,
                        subject,
                        org,
                        project,
                        bound_conversation,
                        chat_conversation_id,
                        session_id,
                        revision,
                    )
    except (aiohttp.ClientError, TimeoutError, RuntimeError, ValueError) as exc:
        logger.warning(
            "chat_work_fallback conversation=%s reason=setup_failed error=%s step=%s",
            chat_conversation_id or "unknown",
            type(exc).__name__,
            str(exc)[:40] if isinstance(exc, RuntimeError) else "",
        )
        return False

    from services.orchestrator.code_mode import process_work, work_failure_reply
    from services.orchestrator.code_context import code_hint
    from services.orchestrator.work_execution import run_requested

    scoped = request.model_copy(
        update={
            "org_id": org,
            "project_id": project,
            "conversation_id": bound_conversation,
            "project_action": "work",
            "work_session_id": session_id,
            # The earlier turns of this chat come along (text only, the last ten):
            # without them a change request found "an empty workspace" and asked
            # which document was meant (staging 2026-11-10).
            "messages": [
                *(
                    ChatMessage(role=message.role, content=message.text[:8000])
                    for message in request.conversation_messages[:-1][-10:]
                    if message.role in {"user", "assistant"} and message.text.strip()
                ),
                ChatMessage(
                    role="user",
                    content=request.user_text
                    + (
                        delivered_file_hint(request)
                        if hint and not setup and approval is None
                        else ""
                    )
                    + (
                        code_hint(
                            [
                                (message.role, message.text)
                                for message in request.conversation_messages[:-1]
                                if message.role in {"user", "assistant"}
                            ],
                            request.user_text,
                        )
                        if not setup
                        and approval is None
                        and (
                            follow_up
                            or run_requested(
                                routed.kind if routed is not None else None,
                                request.user_text,
                            )
                        )
                        else ""
                    )
                    + (MACHINE_SETUP_HINT if setup else "")
                    + (machine_approval_hint(approval) if approval else ""),
                ),
            ],
        }
    )
    from services.orchestrator.deadline import extend_for_path
    from services.orchestrator.request_router import decision as routed_decision

    routed = routed_decision(scoped)
    allowance, routed_skill_seconds = work_allowance(routed)

    # The request may still read as a plain answer (about 120 s): a turn Work
    # answers behind the chat gets the Work allowance (staging -205, a deck
    # change cut at 132 s with an empty answer).
    extend_for_path(request, total=allowance)
    scoped._project_subject = subject
    # The person's own messages, without the hints added above for Work: what
    # the examiner writes its exam from (examiner_turn.start).
    scoped.__dict__["person_messages"] = list(request.person_texts)
    request.__dict__[_PLAN_WORK_KEY] = scoped
    scoped.__dict__["approvals_unattended"] = True
    # The project is shared by all of this person's chats: a name another
    # conversation took is saved as a numbered copy, never overwritten. The
    # earlier answers (full text, links included) say which files are this
    # conversation's own.
    scoped.__dict__["numbered_copies"] = True
    scoped.__dict__["earlier_answers"] = [
        message.text
        for message in request.conversation_messages[:-1]
        if message.role == "assistant" and message.text.strip()
    ]
    # A change of something delivered earlier (the router's follow-up, as for
    # an app): a file of the same format this conversation delivered gets its
    # next version instead of a new name (project_document_tools.publish_revision).
    scoped.__dict__["revises_delivered"] = bool(hint and not setup and approval is None)
    if setup:
        scoped.__dict__["machine_setup_pending"] = True
    if approval is not None:
        scoped.__dict__["machine_approval"] = approval
        # The Work turn starts with the machine tools, as a pending setup does.
        scoped.__dict__["machine_setup_pending"] = True
    before = (item.state, list(item.erreurs), item.reponse)
    failure = ""
    # The start of the exception's message (its type alone said nothing:
    # staging -226, a RuntimeError before Work started left no trace).
    failure_detail = ""
    # The model service's own code and status when it stopped the run (a
    # GatewayError), for the answer that names it.
    provider: tuple[str, int] | None = None
    carried = 0.0

    def retry_on_provider(attempt: int, code: str) -> bool:
        """A run the model service stopped, with nothing delivered, is run once
        more while the turn has time for it (never after a usage limit)."""
        from services.orchestrator.code_mode import PROVIDER_LIMIT_CODES

        left = work_time_limit()
        return (
            attempt == 0
            and code not in PROVIDER_LIMIT_CODES
            and "/deliverables/" not in item.reponse
            and not scoped.__dict__.get(DELIVERABLES_KEY)
            and (left is None or left >= PROVIDER_RETRY_SECONDS)
        )

    for attempt in range(2):
        try:
            await process_work(
                scoped,
                item,
                subject=subject,
                org_id=org,
                project_id=project,
                session_id=session_id,
                wall_clock=work_time_limit(),
                skill_wall_clock=routed_skill_seconds,
                # The run after a failed one is a new run of the turn: it needs
                # its own lease and reservation. Reusing the chat request id
                # refused it at once (ProjectError) and the turn ended after a
                # dropped engine connection (staging 2026-11-13).
                turn_request_id=None if attempt == 0 else str(uuid4()),
            )
            failure = ""
            provider = None
            stopped_by_service = item.state != "done" and "provider_error" in [
                str(error) for error in item.erreurs[len(before[1]) :]
            ]
            if stopped_by_service and retry_on_provider(attempt, "provider_error"):
                # Staging -187: a run stopped by the model service fell back to
                # the chat alone, which said it had no tools to make the file.
                logger.warning(
                    "chat_work_retry conversation=%s error=provider_error",
                    chat_conversation_id or "unknown",
                )
                carried += float(item.cout_eur or 0)
                item.state, item.erreurs, item.reponse = (
                    before[0],
                    list(before[1]),
                    before[2],
                )
                item.work_failure = {}
                continue
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - any Work failure falls back to the chat
            from services.orchestrator.loop import OwnedServerAnswer

            if isinstance(exc, OwnedServerAnswer):
                # The owned server's named answer is the turn's answer, never
                # retried nor explained as a Work failure (staging 2026-12-08).
                raise
            failure = type(exc).__name__
            failure_detail = " ".join(str(exc).split())[:160]
            from services.orchestrator.model import GatewayError

            if isinstance(exc, GatewayError):
                provider = (str(exc.code), int(exc.status or 0))
                if (
                    item.state == before[0]
                    and not item.reponse
                    and retry_on_provider(attempt, provider[0])
                ):
                    logger.warning(
                        "chat_work_retry conversation=%s error=%s",
                        chat_conversation_id or "unknown",
                        provider[0],
                    )
                    carried += float(item.cout_eur or 0)
                    continue
            if isinstance(exc, TimeoutError) and not isinstance(
                exc, aiohttp.ClientError
            ):
                # Work's own time limit, taken from the chat deadline: no time is
                # left to retry or for the chat to answer alone.
                item.erreurs.append("time_limit")
                break
            # A dropped connection while nothing was delivered (state still
            # "received", no answer) is retried once, as a new run with a fresh
            # runtime: the failed run released its lease and removed its
            # containers. On staging a script turn fell back to "code execution
            # is not available" on one dropped connection (ClientOSError,
            # 2026-11-11); an engine connection dropped 9 s into a turn
            # (ServerDisconnectedError, 2026-11-13).
            if (
                attempt == 0
                and isinstance(exc, (aiohttp.ClientError, OSError))
                and item.state == before[0]
                and not item.reponse
                and not scoped.__dict__.get(DELIVERABLES_KEY)
            ):
                logger.warning(
                    "chat_work_retry conversation=%s error=%s",
                    chat_conversation_id or "unknown",
                    failure,
                )
                await asyncio.sleep(2)
                continue
        break
    if carried:
        # The cost of the run stopped before this one stays in the turn's.
        item.cout_eur = float(item.cout_eur or 0) + carried
    if failure or item.state != "done":
        reply = None if failure else work_failure_reply(item, scoped.lang)
        if provider is not None:
            # Stopped by the model service: said with its code and status, a
            # usage limit as a limit (D5), never handed to the chat alone.
            from services.orchestrator.code_mode import provider_failure_reply

            reply = provider_failure_reply(scoped.lang, *provider)
        stopped = (item.state, ",".join(str(error) for error in item.erreurs)[:120])

        def incomplete(outcome: str) -> None:
            # What the person got, not what was computed on the way: the line
            # read "explained=True" for a turn that delivered its file and for
            # one the chat then answered alone (staging 2026-11-12).
            logger.warning(
                "chat_work_incomplete conversation=%s state=%s errors=%s "
                "exception=%s outcome=%s detail=%s",
                chat_conversation_id or "unknown",
                *stopped,
                failure,
                outcome,
                failure_detail,
            )

        produced = str(item.work_failure.get("answer", ""))
        published = published_links(scoped, org, project)
        if item.work_failure.get("category") == "tool_error" and (
            "/deliverables/" in produced or published
        ):
            # The file exists and its links are in the answer: a tool error left
            # open on the way (a refused read, a refused switch) does not turn a
            # delivered file into a failure, in the chat (staging 2026-11-10).
            if "/deliverables/" not in produced:
                produced = "\n\n".join(p for p in (produced.strip(), published) if p)
            item.reponse, item.task_type, item.state = produced, "work", "done"
            item.erreurs, item.work_failure = before[1], {}
            incomplete("file_delivered")
            request.__dict__[_PLAN_OUTCOME_KEY] = True
            return True
        # A machine task or code to run needs Work's tools: the chat alone would
        # answer that it has no access, which is false. It gets the explanation.
        # So does a turn that used the time left before the chat deadline: the
        # chat has no time to answer it alone.
        timed_out = any(
            error in {"time_limit", "wall_clock"}
            for error in item.erreurs[len(before[1]) :]
        )
        # A file already published is never left to the chat alone either: the
        # chat cannot link it, and would make it again or say it failed.
        needs_work = (
            reason in {"remote", "run"} or setup or timed_out or bool(published)
        )
        if needs_work and reply is None:
            # Never hand a run or a machine task to the chat alone, even without a
            # known failure reason: on staging the tool-less chat answered a Go
            # request that hit the time limit with invented "go test" output
            # (2026-11-12). The person gets what failed instead.
            from services.orchestrator.code_mode import stopped_work_reply

            reply = stopped_work_reply(item, scoped.lang)
        if reply is not None and published and "/deliverables/" not in reply:
            # The turn stopped after a publication (time, budget, an exception):
            # the delivered files lead the answer, then why the rest stopped.
            reply = published + "\n\n" + reply
        if reply is not None and (
            item.work_failure.get("category") != "tool_error" or needs_work
        ):
            # A known limit (time, steps, budget) or failing tests: the explanation,
            # with what was produced, is the finished answer of this turn.
            item.reponse, item.task_type, item.state = reply, "work", "done"
            item.work_failure = {}
            incomplete("file_delivered_then_stopped" if published else "explained")
            request.__dict__[_PLAN_OUTCOME_KEY] = False
            return True
        # Anything else: the chat answers by itself, as it did before Work existed
        # behind it. The person never gets a raw failure for a turn the chat can answer.
        item.state, item.erreurs, item.reponse = before[0], before[1], before[2]
        item.work_failure = {}
        # The chat answering alone is told that the run stopped: on staging it
        # said instead that it had no tools to create files (-187).
        request.__dict__["work_stopped"] = True
        incomplete("chat_answers")
        return False
    item.task_type = "work"
    from services.orchestrator.work_delivery import MISSING_KEY

    # A requested file that was not created: the plan stops before its
    # delivery step (work_delivery.py), the answer says why.
    request.__dict__[_PLAN_OUTCOME_KEY] = not scoped.__dict__.get(MISSING_KEY)
    logger.info(
        "chat_work_escalated reason=%s conversation=%s session=%s",
        reason or ("machine_setup" if setup else "follow_up"),
        chat_conversation_id or "unknown",
        session_id,
    )
    return True
