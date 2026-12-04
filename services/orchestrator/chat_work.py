"""Step 1 of unified chat: a plain chat that needs development escalates to Work.

Behind ATLAS_CHAT_WORK=1 (default off), a coding request in a chat without a
project creates a hidden personal "Chats" scratch project (once per user) and a
Work session bound to the conversation, then runs the turn through process_work,
streaming its events into the chat like the project UI does. The Work wall clock
limit applies, not the chat 120 s limit, but it ends before the chat stream's own
deadline: the turn then closes with its explanation instead of a cut stream.
"""

from __future__ import annotations

import asyncio
import re
import logging
import os
import time
from urllib.parse import urlsplit
from typing import Any
from pathlib import Path
from uuid import uuid4

import aiohttp

from services.retrieval.projects import Projects

from packages.work_intent import continues_work, work_reason
from services.orchestrator.chat_pipeline import retrieval_url
from services.orchestrator.chat_schema import ChatMessage, ChatRequest
from services.orchestrator.code_mode import process_work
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

_ACTIVE_RUNS: dict[str, dict[str, object]] = {}


def _run_store() -> Projects:
    from services.retrieval.projects import Projects

    return Projects(Path(os.environ.get("ATLAS_PROJECT_DB", "BRAIN/projects.sqlite")))


def _routed_json(routed: object) -> str | None:
    from services.orchestrator.request_router import Decision

    if not isinstance(routed, Decision):
        return None
    return routed.model_dump_json(exclude_none=True)


def _record_run(
    chat_id: str,
    project_conversation_id: str,
    session_id: str,
    language: str,
    routed: object,
    state: str,
    progress: str | None = None,
) -> None:
    try:
        _run_store().record_detached_work_run(
            chat_id,
            project_conversation_id,
            session_id,
            language,
            _routed_json(routed),
            state,
            progress,
        )
    except Exception:
        logger.warning("chat_work_run_registry_failed", exc_info=True)


def _clear_run(chat_id: str) -> None:
    try:
        _run_store().clear_detached_work_run(chat_id)
    except Exception:
        logger.warning("chat_work_run_registry_clear_failed", exc_info=True)


def _stored_run(chat_id: str) -> dict[str, object] | None:
    try:
        rows = _run_store().detached_work_runs()
    except Exception:
        logger.warning("chat_work_run_registry_read_failed", exc_info=True)
        return None
    for row in rows:
        if str(row["native_chat_id"]) == chat_id:
            return row
    return None


async def recover_interrupted_runs() -> int:
    """Close detached runs left active by a restart and tell their conversation."""
    try:
        rows = _run_store().detached_work_runs("active")
    except Exception:
        logger.warning("chat_work_run_registry_read_failed", exc_info=True)
        return 0
    for row in rows:
        chat_id = str(row["native_chat_id"])
        language = str(row["language"])
        try:
            _run_store().record_detached_work_run(
                chat_id,
                str(row["project_conversation_id"]),
                str(row["work_session_id"]),
                language,
                str(row["routed_decision"] or ""),
                "interrupted",
            )
        except Exception:
            logger.warning(
                "chat_work_run_registry_interrupt_failed conversation=%s", chat_id
            )
            continue
        await append_native_message(
            chat_id, _continuation(language, "interrupted"), language
        )
    return len(rows)


def work_time_limit() -> float | None:
    """Work's own wall clock for a turn run behind the chat.

    The detached task runs without the chat stream's deadline: Work's own
    wall clock and budget apply unchanged.
    """
    from services.orchestrator.code_mode import settings

    return settings().wall_clock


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


def work_stopped_instruction(request: Any) -> str:
    """The system text of a chat answer after a stopped Work run, else empty."""
    return WORK_STOPPED if request.__dict__.get("work_stopped") else ""


def _continuation(language: str, key: str) -> str:
    from services.orchestrator.work_progress import label

    return label(language, f"work_{key}" if key != "closing" else "work_continuing")


async def append_native_message(conversation_id: str, text: str, language: str) -> None:
    """Append an assistant message to the native Open WebUI conversation."""
    from packages.ports import atlas_ports

    base = os.environ.get("ATLAS_WEBUI_URL") or atlas_ports().url("chat_ui")
    token = os.environ.get("ATLAS_WEBUI_ADMIN_TOKEN", "")
    url = urlsplit(base)
    if (
        not conversation_id
        or not token
        or url.scheme not in {"http", "https"}
        or url.username
        or url.password
        or url.query
        or url.fragment
        or (
            url.scheme == "http"
            and url.hostname not in {"127.0.0.1", "localhost", "::1"}
        )
    ):
        logger.warning(
            "chat_work_append_unavailable conversation=%s", conversation_id or "unknown"
        )
        return
    headers = {"Authorization": "Bearer " + token}
    try:
        async with aiohttp.ClientSession(
            trust_env=False, timeout=aiohttp.ClientTimeout(total=30)
        ) as client:
            chat_url = base.rstrip("/") + "/api/v1/chats/" + conversation_id
            async with client.get(
                chat_url, headers=headers, allow_redirects=False
            ) as reply:
                if reply.status != 200:
                    logger.warning("chat_work_append_read status=%s", reply.status)
                    return
                chat = await reply.json()
            history = chat.get("chat", {}).get("history", {})
            messages = history.get("messages")
            if not isinstance(messages, dict):
                logger.warning(
                    "chat_work_append_invalid conversation=%s", conversation_id
                )
                return
            message_id = str(uuid4())
            now = int(time.time())
            messages[message_id] = {
                "id": message_id,
                "role": "assistant",
                "content": text,
                "createdAt": now,
                "updatedAt": now,
                "status": "finished",
            }
            history["currentId"] = message_id
            async with client.post(
                chat_url,
                headers=headers,
                json={"chat": chat.get("chat", {})},
                allow_redirects=False,
            ) as reply:
                if reply.status not in (200, 201):
                    body = await reply.text()
                    logger.warning(
                        "chat_work_append_write status=%s body=%s",
                        reply.status,
                        body[:160],
                    )
    except (aiohttp.ClientError, TimeoutError, ValueError, AttributeError) as exc:
        logger.warning(
            "chat_work_append_failed conversation=%s error=%s",
            conversation_id,
            type(exc).__name__,
        )


def _plan_markdown(event: dict[str, object]) -> str | None:
    """The persisted plan event as a native chat message, or None."""
    from services.orchestrator import work_plan

    if event.get("type") != "plan":
        return None
    output = event.get("output")
    items = output.get("items") if isinstance(output, dict) else None
    if not isinstance(items, list):
        return None
    plan = work_plan.ChatPlan("en", "", route="work")
    plan.update(
        [
            {
                **item,
                "type": item.get("type") or plan._guess(item),
            }
            for item in items
            if isinstance(item, dict)
        ]
    )
    if not plan.shown:
        return None
    return plan.markdown()


def _plan_version(markdown: str) -> int:
    return hash(markdown)


def chat_work_enabled() -> bool:
    return os.environ.get("ATLAS_CHAT_WORK") == "1"


def work_gate_open() -> bool:
    from services.orchestrator.code_ui import project_mode
    from services.orchestrator.code_workspace import work_enabled

    return project_mode() and work_enabled()


def eligible(request: ChatRequest) -> bool:
    """A plain chat turn that may reach Work: no project, no code mode, no attachment."""
    if not chat_work_enabled() or not work_gate_open():
        return False
    if request.project_id is not None or request.org_id is not None:
        return False
    if request.code_mode or request.project_action != "chat":
        return False
    if request.continuation:
        _mark_failed_resume(request)
    if request.has_attachments:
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
) -> tuple[int, dict[str, Any]]:
    from services.orchestrator.project_ui import bounded_json, broker_identity

    resolved = await broker_identity(client, subject, *(_org_project(path)))
    headers = {"X-Atlas-Project-Identity": str(resolved["identity"])}
    if method != "GET":
        # Every mutating project request carries its own idempotency key.
        headers["Idempotency-Key"] = str(uuid4())
    if revision is not None:
        headers["If-Match"] = f'"{revision}"'
    async with client.request(
        method,
        retrieval_url() + path,
        json=body,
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
    return {"conversation_id": str(bound["id"]), "work_session_id": session_id}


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
) -> str:
    status, session = await _public(
        client,
        subject,
        "POST",
        f"/api/atlas/orgs/{org}/projects/{project}/work-sessions",
        {
            "conversation_id": conversation_id,
            "folder_ids": [],
            "base_versions": [],
        },
    )
    if status not in (200, 201) or not isinstance(session.get("id"), str):
        raise RuntimeError("work_session_unavailable")
    return str(session["id"])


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


def _active_reply(request: ChatRequest, item: Interaction, language: str) -> bool:
    chat_id = str(request.__dict__.get("native_chat_id", "") or "")
    run = _ACTIVE_RUNS.get(chat_id)
    if run is None or run.get("state") != "active":
        return False
    item.state, item.task_type = "done", "work"
    item.reponse = _continuation(language, "running")
    return True


def _mark_failed_resume(request: ChatRequest) -> None:
    chat_id = str(request.__dict__.get("native_chat_id", "") or "")
    run = _ACTIVE_RUNS.get(chat_id)
    if run is not None and run.get("state") != "failed":
        return
    row = _stored_run(chat_id) if run is None else None
    if run is None and row is None:
        return
    from services.orchestrator.request_router import DECISION_KEY, decision

    routed = request.__dict__.get(DECISION_KEY) or decision(request)
    if routed is None or not routed.follow_up:
        return
    request.__dict__["resumes_failed_work"] = True


def _failed_resume(request: ChatRequest) -> bool:
    _mark_failed_resume(request)
    return bool(request.__dict__.get("resumes_failed_work"))


# Set on the request: the planning call (work_plan.py) and the outcome of the
# Work turn for its plan (True: delivered; False: stopped and explained).
_PLANNING_KEY = "work_planning"
_PLAN_OUTCOME_KEY = "work_plan_outcome"


def _start_plan(request: ChatRequest, kind: str | None) -> None:
    """Ask for the plan while the workspace is being prepared (17 to 31 s for
    code on staging): it is on screen before Work's first step, and Work
    reads it when its instructions are built (work_plan.instruction)."""
    from services.orchestrator import work_estimates, work_plan

    plan = work_plan.current.get()
    if plan is None or plan.shown or plan.finished:
        return
    plan.route = work_estimates.route(kind)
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
    plan = work_plan.current.get()
    if plan is None or plan.finished:
        return
    outcome = request.__dict__.pop(_PLAN_OUTCOME_KEY, None)
    if outcome is None:
        # Not handed to Work after all, or failed before an answer.
        plan.discard()
        return
    plan.finish(bool(outcome), item.cout_eur)


async def _escalate(request: ChatRequest, item: Interaction) -> bool:
    if not eligible(request):
        return False
    chat_conversation_id = str(getattr(request, "native_chat_id", "") or "") or None
    if chat_conversation_id and _active_reply(request, item, request.lang):
        return True
    from services.orchestrator.request_router import decision

    routed = decision(request)
    failed_resume = _failed_resume(request)
    reason: str | None
    if routed is not None:
        # The model decided (ATLAS_MODEL_ROUTER=1): a file, code to run or a
        # machine task goes to Work; a follow-up of another kind ("other") goes
        # back to a workspace this conversation already has; an answer, research,
        # drawing or app stays in the chat.
        reason = routed.kind if routed.work else None
        follow_up = reason is None and routed.follow_up and routed.kind == "other"
        # A changed file says which kind it was delivered as (see below).
        hint = routed.follow_up
    else:
        reason = "run" if failed_resume else work_reason(request.user_text)
        # A change or a rerun in a conversation that already reached Work goes back
        # to its workspace; anything else stays an ordinary chat turn.
        follow_up = reason is None and continues_work(request.user_text)
        hint = follow_up
    # The answer to "run this command, then tell me when it is done" goes back to
    # the Work session that showed it, which verifies and continues the task.
    setup = machine_setup_pending(request) and (
        routed.kind not in _CHAT_KINDS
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
    if failed_resume:
        follow_up = True
        reason = reason or "run"
    if reason is None and not (follow_up and chat_conversation_id):
        return False
    # The same subject as the project interface (the verified email), so the
    # links to the produced files open for the person who asked. The budget
    # identity (an interface user id) is another member and got 404 on them.
    subject = str(
        getattr(request, "_project_subject", None)
        or getattr(request, "artifact_owner", "")
        or ""
    ).strip()
    if not subject or "@" not in subject:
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
            if existing is not None:
                bound_conversation, session_id = (
                    existing["conversation_id"],
                    existing["work_session_id"],
                )
            else:
                title = " ".join(request.user_text.split())[:80] or "Chat"
                bound_conversation, revision = await _create_conversation(
                    client, subject, org, project, title
                )
                session_id = await _ensure_work_session(
                    client, subject, org, project, bound_conversation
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

    from services.orchestrator.code_mode import work_failure_reply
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
    from services.orchestrator.chat_schema import ROUTED_SECONDS
    from services.orchestrator.deadline import extend_for_path

    # The request may still read as a plain answer (about 120 s): a turn Work
    # answers behind the chat gets the routed Work allowance (staging -205, a
    # deck change cut at 132 s with an empty answer).
    extend_for_path(request, total=ROUTED_SECONDS)
    scoped._project_subject = subject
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
    resume = bool(request.__dict__.get("resumes_failed_work"))
    if resume:
        assert chat_conversation_id is not None
        _ACTIVE_RUNS.pop(chat_conversation_id, None)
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
    work_task: asyncio.Task[bool] | None = None
    detached_item = Interaction()
    detached_tasks: dict[str, object] = {}
    detached_deadline: float | None = None
    detached_provider: tuple[str, int] | None = None

    def _run_result(result: Interaction) -> bool:
        return result.state == "done" and not result.erreurs and not result.work_failure

    def _normalize_failure(result: Interaction) -> bool:
        from services.orchestrator.code_mode import work_failure_reply

        errors = ",".join(str(error) for error in result.erreurs)[:120]
        reply = work_failure_reply(result, scoped.lang)
        produced = str(result.work_failure.get("answer", ""))
        if (
            result.work_failure.get("category") == "tool_error"
            and "/deliverables/" in produced
        ):
            result.reponse, result.task_type, result.state = produced, "work", "done"
            result.erreurs, result.work_failure = before[1], {}
            logger.warning(
                "chat_work_incomplete conversation=%s state=%s errors=%s "
                "exception= outcome=file_delivered detail=",
                chat_conversation_id or "unknown",
                result.state,
                errors,
            )
            return True
        timed_out = any(
            error in {"time_limit", "wall_clock"}
            for error in result.erreurs[len(before[1]) :]
        )
        project_gone = result.work_failure.get("category") == "project_gone"
        needs_work = reason in {"remote", "run"} or setup or timed_out or project_gone
        if needs_work and reply is None:
            from services.orchestrator.code_mode import stopped_work_reply

            reply = stopped_work_reply(result, scoped.lang)
        if reply is not None and (
            result.work_failure.get("category") != "tool_error" or needs_work
        ):
            result.reponse, result.task_type, result.state = reply, "work", "done"
            result.erreurs, result.work_failure = list(before[1]), {}
            logger.warning(
                "chat_work_incomplete conversation=%s state=%s errors=%s "
                "exception= outcome=explained detail=",
                chat_conversation_id or "unknown",
                result.state,
                ",".join(str(error) for error in result.erreurs)[:120],
            )
            return True
        result.state, result.erreurs, result.reponse = (
            before[0],
            list(before[1]),
            before[2],
        )
        request.__dict__["work_stopped"] = True
        logger.warning(
            "chat_work_incomplete conversation=%s state=%s errors=%s "
            "exception= outcome=chat_answers detail=",
            chat_conversation_id or "unknown",
            result.state,
            errors,
        )
        return False

    async def _run_work() -> bool:
        from services.orchestrator.project_transcript import process_scoped_project
        from services.orchestrator.stream_client import sink_context

        nonlocal carried, detached_item, detached_provider
        chat_id = chat_conversation_id
        assert chat_id is not None

        _record_run(
            chat_id,
            bound_conversation,
            session_id,
            scoped.lang,
            routed,
            "active",
        )
        scoped._transcript_key = "chat-work:" + str(uuid4())
        plan_versions: set[int] = set()

        async def detached_sink(event: dict[str, object]) -> None:
            project_event = event.get("project")
            if not isinstance(project_event, dict):
                return
            markdown = _plan_markdown(project_event)
            if markdown is None:
                return
            version = _plan_version(markdown)
            if version in plan_versions:
                return
            plan_versions.add(version)
            _record_run(
                chat_id,
                bound_conversation,
                session_id,
                scoped.lang,
                routed,
                "active",
                markdown,
            )
            await append_native_message(chat_id, markdown, scoped.lang)

        scoped.__dict__["detached_plan_sink"] = detached_sink

        def retry_detached_provider(attempt: int, code: str) -> bool:
            from services.orchestrator.code_mode import PROVIDER_LIMIT_CODES

            work_limit = work_time_limit()
            return (
                attempt == 0
                and code not in PROVIDER_LIMIT_CODES
                and "/deliverables/" not in detached_item.reponse
                and (work_limit is None or work_limit >= PROVIDER_RETRY_SECONDS)
            )

        for attempt in range(2):
            try:
                token = sink_context.set(detached_sink)
                try:
                    await process_scoped_project(
                        scoped,
                        detached_item,
                        turn_request_id=None if attempt == 0 else str(uuid4()),
                    )
                finally:
                    sink_context.reset(token)
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                break
            except Exception as exc:
                from services.orchestrator.model import GatewayError

                if isinstance(exc, GatewayError):
                    detached_provider = (str(exc.code), int(exc.status or 0))
                if (
                    attempt == 0
                    and isinstance(exc, GatewayError)
                    and retry_detached_provider(attempt, str(exc.code))
                ):
                    logger.warning(
                        "chat_work_retry conversation=%s error=%s",
                        chat_id,
                        str(exc.code),
                    )
                    continue
                if (
                    attempt == 0
                    and isinstance(exc, (aiohttp.ClientError, OSError))
                    and detached_item.state == before[0]
                    and not detached_item.reponse
                ):
                    logger.warning(
                        "chat_work_retry conversation=%s error=%s",
                        chat_id,
                        type(exc).__name__,
                    )
                    continue
                logger.warning(
                    "chat_work_detached_exception conversation=%s",
                    chat_id,
                    exc_info=True,
                )
                break
            stopped_by_service = detached_item.state != "done" and "provider_error" in [
                str(error) for error in detached_item.erreurs
            ]
            if stopped_by_service and detached_provider is None:
                detached_provider = ("provider_error", 0)
            if stopped_by_service and retry_detached_provider(
                attempt, "provider_error"
            ):
                logger.warning(
                    "chat_work_retry conversation=%s error=provider_error",
                    chat_id,
                )
                carried += detached_item.cout_eur
                detached_item = Interaction()
                detached_item.cout_eur = carried
                detached_provider = None
                detached_item.request_id = "chatcmpl-" + uuid4().hex
                scoped._transcript_key = "chat-work:" + str(uuid4())
                continue
            break
        detached_item.cout_eur += carried
        if not _run_result(detached_item):
            if detached_provider is not None:
                from services.orchestrator.code_mode import provider_failure_reply

                detached_item.reponse = provider_failure_reply(
                    scoped.lang,
                    *detached_provider,
                )
                detached_item.state, detached_item.task_type = "done", "work"
                detached_item.erreurs = list(before[1])
                detached_item.work_failure = {}
            else:
                _normalize_failure(detached_item)
        return _run_result(detached_item)

    if chat_conversation_id is not None:
        chat_id = chat_conversation_id
        from services.orchestrator.deadline import detached_context, remaining

        loop = asyncio.get_running_loop()

        def _finished(task: asyncio.Task[bool]) -> None:
            try:
                delivered = task.result()
            except asyncio.CancelledError:
                delivered = False
                logger.warning(
                    "chat_work_detached_cancelled conversation=%s",
                    chat_id,
                )
            except Exception as exc:
                delivered = False
                logger.warning(
                    "chat_work_detached_failed conversation=%s error=%s",
                    chat_conversation_id,
                    type(exc).__name__,
                )
            if not delivered:
                _ACTIVE_RUNS[chat_id] = {
                    "state": "failed",
                    "task": task,
                    "session_id": session_id,
                    "language": scoped.lang,
                    "routed": routed,
                }
                _record_run(
                    chat_id,
                    bound_conversation,
                    session_id,
                    scoped.lang,
                    routed,
                    "failed",
                )
            else:
                _ACTIVE_RUNS.pop(chat_id, None)
                _clear_run(chat_id)
            text = (
                detached_item.reponse
                if delivered
                else _continuation(scoped.lang, "failed")
            )
            try:
                append_task = loop.create_task(
                    append_native_message(chat_id, text, scoped.lang)
                )
                detached_tasks["append"] = append_task
            except RuntimeError:
                logger.warning("chat_work_append_no_loop conversation=%s", chat_id)

        detached_deadline = remaining()
        work_task = loop.create_task(_run_work(), context=detached_context())
        _ACTIVE_RUNS[chat_id] = {
            "state": "active",
            "task": work_task,
            "session_id": session_id,
            "language": scoped.lang,
            "routed": routed,
        }
        work_task.add_done_callback(_finished)
        request.__dict__["detached_work_task"] = work_task
        request.__dict__["detached_tasks"] = detached_tasks
        if detached_deadline is None:
            await work_task
        else:
            try:
                margin = float(
                    os.environ.get("ATLAS_DETACHED_WAIT_MARGIN", CHAT_ANSWER_SECONDS)
                )
                await asyncio.wait_for(
                    asyncio.shield(work_task),
                    timeout=max(0.0, detached_deadline - margin),
                )
            except TimeoutError:
                pass
            except asyncio.CancelledError:
                raise
        if not work_task.done():
            item.state, item.task_type = "done", "work"
            item.reponse = _continuation(scoped.lang, "closing")
            request.__dict__[_PLAN_OUTCOME_KEY] = True
            request.__dict__["detached_work_task"] = work_task
            request.__dict__["detached_tasks"] = detached_tasks
            return True
        if work_task.done():
            if _run_result(detached_item):
                item.reponse = detached_item.reponse
                item.cout_eur = detached_item.cout_eur
                item.erreurs = detached_item.erreurs
                item.work_failure = detached_item.work_failure
                item.task_type = "work"
                item.state = "done"
                request.__dict__[_PLAN_OUTCOME_KEY] = True
                return True
            item.state = detached_item.state
            item.erreurs = detached_item.erreurs
            item.reponse = detached_item.reponse
            item.work_failure = detached_item.work_failure
            item.cout_eur = detached_item.cout_eur
            request.__dict__["detached_work_task"] = work_task
            request.__dict__["detached_tasks"] = detached_tasks
            return False
        return False

    def retry_on_provider(attempt: int, code: str) -> bool:
        """A run the model service stopped, with nothing delivered, is run once
        more while the turn has time for it (never after a usage limit)."""
        from services.orchestrator.code_mode import PROVIDER_LIMIT_CODES

        left = work_time_limit()
        return (
            attempt == 0
            and code not in PROVIDER_LIMIT_CODES
            and "/deliverables/" not in item.reponse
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
                and not isinstance(exc, asyncio.TimeoutError)
                and item.state == before[0]
                and not item.reponse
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
        if (
            item.work_failure.get("category") == "tool_error"
            and "/deliverables/" in produced
        ):
            # The file exists and its links are in the answer: a tool error left
            # open on the way (a refused read, a refused switch) does not turn a
            # delivered file into a failure, in the chat (staging 2026-11-10).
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
        needs_work = reason in {"remote", "run"} or setup or timed_out
        if needs_work and reply is None:
            # Never hand a run or a machine task to the chat alone, even without a
            # known failure reason: on staging the tool-less chat answered a Go
            # request that hit the time limit with invented "go test" output
            # (2026-11-12). The person gets what failed instead.
            from services.orchestrator.code_mode import stopped_work_reply

            reply = stopped_work_reply(item, scoped.lang)
        if reply is not None and (
            item.work_failure.get("category") != "tool_error" or needs_work
        ):
            # A known limit (time, steps, budget) or failing tests: the explanation,
            # with what was produced, is the finished answer of this turn.
            item.reponse, item.task_type, item.state = reply, "work", "done"
            item.work_failure = {}
            incomplete("explained")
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
