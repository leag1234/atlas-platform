"""Loopback OpenAI-compatible adapter with one journal row on every outcome."""

from packages.profiles import chat_ui_profiles, default_profile
from packages.limits import LimitError
from packages.configuration import (
    configuration_names,
    guest_configuration_failure,
    temporarily_unavailable,
)
import logging
import re

import asyncio
import json
import os
import time
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import ValidationError
from packages.validation import describe_validation
from packages.image_upload import UploadError
from services.orchestrator import image_store
from services.orchestrator.image_store import prepare_uploads
import html

from services.orchestrator.chat_pipeline import process, source
from services.orchestrator.chat_schema import ChatRequest
from services.orchestrator.source_truth import visible_sources
from services.orchestrator.stream_client import sink_context, metadata_only_context
from services.orchestrator.deadline import request_deadline
from services.orchestrator.substitution_notice import turn_substitution
from services.orchestrator import time_cut
from services.orchestrator.chat_stream import response as stream_response
from services.orchestrator.model import GatewayError
from packages.owned_server import OwnedServerUnavailable
from packages.provider_calls import settle_unknown, track, use
from services.orchestrator.interactions import Interaction, write_interaction
from services.orchestrator.daily_budget import (
    BudgetRefusal,
    DailyLedger,
    maintenance_message,
    user_from_headers,
)
from services.orchestrator.cancellation import NOTE_MAX, cancel, note

from services.orchestrator.project_ui import (
    ProjectGate,
    browser_origin,
    public_error,
    router as project_router,
)
from services.retrieval.project_identity import ProjectError
from services.orchestrator.code_ui import project_mode
from services.orchestrator.mcp_confirmation import router as mcp_router
from services.orchestrator.connectors import router as connector_router
from services.orchestrator.code_api import router as code_router

from services.orchestrator.image_store import router as image_router
from services.orchestrator.pictures.routes import router as picture_router
from services.orchestrator.artifact_routes import router as artifact_router
from services.orchestrator.artifact_routes import ArtifactHeadersMiddleware

from services.orchestrator.app import app as harness_app
from services.orchestrator.user_memory_ui import router as user_memory_router
from services.orchestrator.conversation_privacy import router as privacy_router
from services.orchestrator.voice_ui import router as voice_router
from services.orchestrator.dictation import router as dictation_router
from services.orchestrator.connector_agent import router as connector_agent_router
from services.orchestrator.machine_connect import router as machine_connect_router

from services.orchestrator.api_key_edge import (
    app as key_app,
    principal as key_principal,
    key_call,
)
from services.orchestrator.experiments import (
    APPLIED_HEADER,
    bind as bind_experiment,
    reset as reset_experiment,
)
from services.orchestrator.api_keys import KeyQuotaError
from services.orchestrator.api_key_ui import router as key_ui_router


from services.orchestrator import slash_commands
from services.orchestrator.project_scheduler import lifespan as scheduler_lifespan

app = FastAPI(title="ATLAS chat", lifespan=scheduler_lifespan)
app.add_middleware(ProjectGate)
app.add_middleware(ArtifactHeadersMiddleware)
app.mount("/harness", harness_app)

app.include_router(image_router)
app.include_router(picture_router)
app.include_router(artifact_router)

app.include_router(mcp_router)
app.include_router(connector_router)

app.include_router(code_router)
# Before the project proxy, which owns every other /api/atlas route.
app.include_router(machine_connect_router)
app.include_router(connector_agent_router)


@app.post("/api/atlas/nearby-location")
async def nearby_location(request: Request) -> Response:
    from services.orchestrator.location import Location, location_tickets

    if request.headers.get("origin") not in (None, str(request.base_url).rstrip("/")):
        return JSONResponse({"error": "origin_rejected"}, status_code=403)
    try:
        body = bytearray()
        async with asyncio.timeout(5):
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > 2048:
                    return JSONResponse(
                        {"error": "location_size_limit"}, status_code=413
                    )
        location = Location.model_validate_json(body)
        token = location_tickets.issue(location)
    except (ValueError, TimeoutError):
        return JSONResponse(
            {"error": "location_invalid_or_unavailable"}, status_code=400
        )
    return JSONResponse({"location_ref": token}, headers={"Cache-Control": "no-store"})


@app.get("/api/atlas/version")
async def running_version() -> Response:
    """The product version and the build this instance runs (account menu)."""
    from services.orchestrator.running_version import running

    return JSONResponse(running(), headers={"Cache-Control": "no-cache"})


@app.delete("/api/atlas/nearby-location/{token}")
async def remove_nearby_location(token: UUID, request: Request) -> Response:
    from services.orchestrator.location import location_tickets

    if request.headers.get("origin") not in (None, str(request.base_url).rstrip("/")):
        return Response(status_code=403)
    location_tickets.take(str(token))
    return Response(status_code=204)


app.include_router(key_ui_router)
app.include_router(user_memory_router)
app.include_router(privacy_router)
app.include_router(voice_router)
app.include_router(dictation_router)
app.mount("/api/atlas/v1", key_app)
app.include_router(project_router)


_UPSTREAM_URL = re.compile(r"https?://[^\s'\"]+", re.I)


def public_error_detail(detail: str) -> str:
    """Keep upstream topology out of API errors and therefore host UI toasts."""
    return _UPSTREAM_URL.sub("upstream service", detail)


@app.post("/atlas/cancel/{token}")
async def cancel_chat(token: UUID, request: Request) -> Response:
    """Cancel one browser-owned stream without relying on proxy disconnects."""
    if request.headers.get("origin") not in (None, str(request.base_url).rstrip("/")):
        return JSONResponse({"error": "origin_rejected"}, status_code=403)
    return Response(status_code=202 if cancel(str(token)) else 404)


@app.post("/atlas/note/{token}")
async def note_chat(token: UUID, request: Request) -> Response:
    """A message the person sends while an answer is being written ("send now").

    The answer reads it before its next step. 404 once that answer has ended: the
    interface then sends the text as the next ordinary message.
    """
    if request.headers.get("origin") not in (None, str(request.base_url).rstrip("/")):
        return JSONResponse({"error": "origin_rejected"}, status_code=403)
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "invalid_request"}, status_code=400)
    text = body.get("text") if isinstance(body, dict) else None
    if not isinstance(text, str) or not text.strip() or len(text) > NOTE_MAX:
        return JSONResponse({"error": "invalid_request"}, status_code=400)
    return Response(status_code=202 if note(str(token), text) else 404)


@app.post("/v1/audio/{operation}")
async def trial_audio(operation: str) -> JSONResponse:
    return JSONResponse(
        {
            "error": "speech_unavailable",
            "message": "Speech is not enabled on this installation.",
        },
        status_code=503,
    )


@app.get("/v1/models")
def models() -> dict[str, object]:
    return {
        "object": "list",
        "data": [
            {"id": name, "object": "model", "created": 0, "owned_by": "atlas"}
            for name in chat_ui_profiles()
        ],
    }


@app.get("/sources/{key}")
async def sources(key: str) -> Response:
    if len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
        return JSONResponse({"error": "invalid_chunk_id"}, status_code=400)
    try:
        passage = await source(key)
    except (ValueError, RuntimeError, OSError):
        return JSONResponse({"error": "source_unavailable"}, status_code=404)
    return HTMLResponse(
        "<meta charset=utf-8><title>Source ATLAS</title><h1>"
        + html.escape(str(passage["source"]))
        + "</h1><pre style='white-space:pre-wrap'>"
        + html.escape(str(passage["text"]))
        + "</pre>",
        headers={
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'"
        },
    )


async def process_request(payload: ChatRequest, item: Interaction) -> None:
    token = key_call.set(payload._api_key_request)
    picture_token = image_store.key_subject.set(payload.__dict__.get("key_subject"))
    downstream = sink_context.get()

    async def collect(event: dict[str, object]) -> None:
        if "phase" in event and event["phase"] != "generating":
            item.steps.append(dict(event))
        if event.get("phase") == "provider_fallback":
            # The selected model's provider failed and its fallback answers:
            # the turn names the model that answered (C15).
            item.provider_fallback = True
        if downstream:
            await downstream(event)

    metadata_token = metadata_only_context.set(not payload.stream)
    sink_token = sink_context.set(collect)
    try:
        if not await slash_commands.serve(payload, item):
            await process(payload, item)
    finally:
        sink_context.reset(sink_token)
        metadata_only_context.reset(metadata_token)
        key_call.reset(token)
        image_store.key_subject.reset(picture_token)


def end_by_time(
    payload: ChatRequest, item: Interaction, elapsed: float
) -> dict[str, object]:
    """A non-streamed turn cut by a time limit (time_cut.py): never empty.

    The answer is what was written, then one sentence in the person's language;
    the measured values stay in the record and in ``atlas.cut``.
    """
    limit = payload.timeout_seconds + item.startup_seconds
    item.state = "error"
    if not time_cut.by_time(item.erreurs):
        item.erreurs.append("timeout")
    item.rejection = {
        "code": "timeout",
        "message": f"Timeout: {elapsed:.3f} seconds elapsed, limit {limit:.3f} seconds",
    }
    draft = time_cut.current.get()
    text = time_cut.written(draft)
    item.reponse = time_cut.answer(
        text,
        time_cut.closing(
            payload.answer_language,
            written=bool(text),
            finished=bool(text) and draft is not None and draft.finished,
            limit=limit,
        ),
    )
    return {
        "code": "timeout",
        "elapsed_seconds": round(elapsed, 3),
        "limit_seconds": round(limit, 3),
    }


async def execute(
    request: Request, payload: ChatRequest, item: Interaction, remaining: float
) -> None:
    async with request_deadline(remaining):
        task = asyncio.create_task(process_request(payload, item))
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=0.1)
                if await request.is_disconnected() and not (
                    payload.project_action == "work" or payload.code_mode
                ):
                    # A Work turn goes on without its client (chat_stream.
                    # outlives_stream); any other turn stops with it.
                    raise asyncio.CancelledError
            await task
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@app.post("/v1/chat/completions")
async def chat(request: Request) -> Response:
    authenticated_key = key_principal(request)
    experiment_identities: tuple[str, ...] = (
        request.headers.get("x-openwebui-user-email", ""),
        request.headers.get("x-openwebui-user-id", ""),
    )
    if authenticated_key is not None:
        experiment_identities += (
            authenticated_key.id,
            "api-key:" + authenticated_key.id,
            authenticated_key.subject,
            authenticated_key.budget_user,
        )
    experiment_applied = bind_experiment(
        request.headers.get("x-atlas-experiment", ""),
        experiment_identities,
    )
    if authenticated_key is not None:
        pass  # Only the mounted Bearer edge can populate this server-side principal.
    elif project_mode() and (
        request.headers.get("origin") is not None
        or request.headers.get("sec-fetch-site") is not None
        or request.headers.get("authorization", "").startswith("Bearer atl_")
    ):
        # Browser calls and Atlas API keys keep the strict project origin check
        # (keys must go through the key edge); the chat UI backend calls this
        # endpoint server to server, without browser fetch metadata.
        try:
            browser_origin(request)
        except ProjectError as exc:
            return public_error(exc)
    elif request.headers.get("origin") not in (None, str(request.base_url).rstrip("/")):
        return JSONResponse({"error": "origin_rejected"}, status_code=403)
    item, started = Interaction(), time.monotonic()
    calls = track()
    # How the turn was charged: its measured cost, or the reservation kept when a
    # provider call may have consumed unmeasured tokens (reported to the caller).
    billing = {"kind": "measured"}
    status, code, payload = 200, "", None
    streaming = False
    # A non-streamed turn cut by a time limit: its measured values.
    cut: dict[str, object] | None = None
    detail = ""
    retry_after: int | None = None
    # The owned server's measured values (strict privacy), as the direct models send them.
    owned_values: dict[str, object] = {}
    from services.orchestrator import owned_wait

    # Strict privacy: how long this request may wait for the owned server to start
    # (X-Atlas-Owned-Wait, the full wait by default; owned_wait.py).
    owned_wait.accepted.set(owned_wait.request_wait(request))
    try:
        body = bytearray()
        async with asyncio.timeout(5):
            async for piece in request.stream():
                body.extend(piece)
                if len(body) > 32 * 1024 * 1024:
                    status, code = 413, "request_size_exceeded"
                    detail = f"Request body: {len(body)} bytes, limit {32 * 1024 * 1024} bytes"
                    break
        if not code:
            try:
                raw = json.loads(body)
                if (
                    os.environ.get("ATLAS_TRIAL") == "1"
                    and isinstance(raw, dict)
                    and raw.get("code_mode") is True
                ):
                    return JSONResponse(
                        {
                            "error": "code_mode_unavailable",
                            "message": "Code mode is unavailable in the Docker trial. See the full stack installation guide.",
                        },
                        status_code=503,
                    )
                if (
                    isinstance(raw, dict)
                    and isinstance(raw.get("messages"), list)
                    and raw["messages"]
                ):
                    last = raw["messages"][-1]
                    if isinstance(last, dict):
                        content = last.get("content", "")
                        if isinstance(content, str):
                            item.question = content[:32000]
                        elif isinstance(content, list):
                            item.question = "\n".join(
                                p["text"]
                                for p in content
                                if isinstance(p, dict)
                                and p.get("type") == "text"
                                and isinstance(p.get("text"), str)
                            )[:32000]
                from services.orchestrator.project_transcript import authenticate_chat

                scoped_subject, scoped_key = await authenticate_chat(request, raw)
                raw, item.uploads, item.uploaded_images = await asyncio.to_thread(
                    prepare_uploads, raw, user_from_headers(request.headers)
                )
                if isinstance(raw, dict) and "location_ref" in raw:
                    from services.orchestrator.location import location_tickets

                    reference = raw.pop("location_ref")
                    if isinstance(reference, str):
                        raw["location"] = location_tickets.take(reference)
                # Turns the compaction drops, for the conversation state (None when the
                # state is off or nothing was dropped).
                state_dropped: list[Any] | None = None
                recall_messages: list[Any] | None = None
                if (
                    isinstance(raw, dict)
                    and isinstance(raw.get("messages"), list)
                    and len(raw["messages"]) <= 2000
                ):
                    from packages.chat_context import compact_messages
                    from packages.profiles import context_window
                    from services.orchestrator.experiments import switch

                    if (
                        switch(
                            "ATLAS_CHAT_CONTEXT",
                            os.environ.get("ATLAS_CHAT_CONTEXT", "off"),
                        )
                        == "on"
                    ):
                        model = raw.get("model")
                        if not isinstance(model, str) or not model:
                            model = default_profile()
                        window = context_window(
                            model,
                            vision=any(
                                isinstance(item, dict)
                                and isinstance(item.get("content"), list)
                                and any(
                                    isinstance(part, dict)
                                    and part.get("type") == "image_url"
                                    for part in item["content"]
                                )
                                for item in raw["messages"]
                            ),
                        )
                        original_messages = raw["messages"]
                        # None until a compaction pass has run (the state step can fail first).
                        compaction: dict[str, Any] | None = None
                        recall_enabled = (
                            switch(
                                "ATLAS_CHAT_RECALL",
                                os.environ.get("ATLAS_CHAT_RECALL", "off"),
                            )
                            == "on"
                        )
                        state_enabled = (
                            switch(
                                "ATLAS_CHAT_STATE",
                                os.environ.get("ATLAS_CHAT_STATE", "off"),
                            )
                            == "on"
                        )
                        if state_enabled:
                            from packages.chat_context import token_budget
                            from services.orchestrator import chat_state

                            try:
                                raw["messages"], compaction = compact_messages(
                                    original_messages,
                                    window,
                                    downstream_max_messages=92,
                                )
                                if compaction["dropped"]:
                                    # The state takes room in the budget, so this second pass
                                    # can drop more turns: the state covers what it drops.
                                    raw["messages"], compaction = compact_messages(
                                        original_messages,
                                        window,
                                        token_budget_override=max(
                                            1,
                                            token_budget(window)
                                            - chat_state.STATE_TOKEN_BUDGET,
                                        ),
                                        downstream_max_messages=91,
                                    )
                                    state_dropped = [
                                        original_messages[index]
                                        for index in compaction["dropped_indices"]
                                    ]
                            except Exception as exc:
                                # Fail closed: the turn goes on with the compacted history
                                # (or the original one) and no state.
                                state_dropped = None
                                chat_state.log_failure(exc)
                        else:
                            raw["messages"], compaction = compact_messages(
                                original_messages, window
                            )
                        if (
                            recall_enabled
                            and compaction is not None
                            and (compaction["folded"] or compaction["dropped"])
                        ):
                            recall_messages = original_messages
                payload = ChatRequest.model_validate(raw)
                if state_dropped is not None:
                    payload.__dict__["chat_state_dropped"] = state_dropped
                if recall_messages is not None:
                    payload.__dict__["chat_recall_messages"] = recall_messages
                payload._api_key_request = authenticated_key is not None
                payload._profile_named = bool(
                    getattr(request.state, "profile_named", False)
                )
                payload._project_subject = scoped_subject
                payload._transcript_key = scoped_key
                from services.orchestrator.connectors import authenticate

                if not payload._api_key_request:
                    await authenticate(request, payload)
                    await slash_commands.identify(request, payload)
                # An API-key caller has no interface identity, so no organisation
                # catalog to read: it gets the built-in skills (catalog None).
                if not payload.org_id and not payload._api_key_request:
                    from services.orchestrator.skill_catalog import ordinary_catalog

                    # The organisation catalog is optional: when the caller's
                    # identity cannot be resolved for it (for example the
                    # interface adapter path), the turn keeps the built-in skills
                    # instead of failing (staging 304: every UI chat answered 401).
                    try:
                        payload._skill_catalog = await ordinary_catalog(request)
                    except ProjectError as exc:
                        logging.getLogger(__name__).warning(
                            "skill_catalog_unavailable status=%s",
                            getattr(exc, "status", ""),
                        )
                        payload._skill_catalog = None
            except UploadError as exc:
                status, code, detail = 413, exc.code, str(exc)
            except ValidationError as exc:
                status, code = 400, "invalid_request"
                detail = describe_validation(exc)
            except json.JSONDecodeError:
                status = 413 if len(body) > 160000 else 400
                code = "invalid_request"
                detail = f"Malformed JSON: {len(body)} bytes; malformed-body diagnostic limit 160000 bytes"
            except (ValueError, OSError):
                status, code, detail = (
                    400,
                    "invalid_request",
                    "Invalid JSON or image data",
                )
        if payload is not None:
            from packages import addressing
            from packages.language import conversation_language

            # The person's words for the register of service text (C13); set
            # in this request's own task, like the owned wait above.
            addressing.begin(payload.person_texts, payload.answer_language)
            lang = conversation_language(
                payload.conversation_messages, payload.ui_locale
            )
            if (
                os.environ.get("ATLAS_KILL_SWITCH_FILE")
                and Path(os.environ["ATLAS_KILL_SWITCH_FILE"]).exists()
            ):
                raise BudgetRefusal("maintenance", 0, 0, lang)
            user, ledger = user_from_headers(request.headers), DailyLedger()
            aliases: tuple[str, ...] = ()
            if payload._project_subject:
                from services.orchestrator.budget_identity import person_bucket

                # The person's one bucket, shared with their chat and API keys.
                user = await person_bucket(payload._project_subject, ledger)
                aliases = (payload._project_subject,)
            elif (
                authenticated_key is None
                and request.headers.get("x-openwebui-user-id", "").strip()
            ):
                # The interface asserts the account id and email together: the
                # person's project and scheduled spend then joins this bucket.
                ledger.remember_alias(
                    request.headers.get("x-openwebui-user-email", ""), user
                )
            from services.orchestrator.request_owners import record as record_owner

            artifact_owner = payload._project_subject or (
                authenticated_key.subject
                if authenticated_key is not None
                else request.headers.get("x-openwebui-user-email")
            )

            # Bind this request's user-file directory to the caller before any file
            # exists: the download relay serves it to this identity only.
            record_owner(item.request_id, artifact_owner)
            reserve = Decimal("0.30" if payload.has_attachments else "0.10")
            if payload.picture_turn:
                from services.orchestrator.pictures.turn import turn_ceiling

                reserve = max(reserve, turn_ceiling())
            if payload.code_mode and project_mode():
                return public_error(ProjectError(409, "feature_not_available"))
            if payload.code_mode or payload.project_action == "work":
                from services.orchestrator.code_mode import settings

                reserve = settings().cost
            command = slash_commands.command_of(payload)
            if command is not None and command.stored:
                # Costs nothing, and is most wanted once a limit is reached.
                reserve = Decimal(0)
            reservation = ledger.reserve_cost(user, reserve, lang, aliases=aliases)
            key_reservation = None
            if authenticated_key is not None:
                try:
                    key_reservation = request.state.key_store.reserve(
                        authenticated_key.id, int(reserve * 1000000)
                    )
                except (KeyQuotaError, PermissionError, ValueError):
                    ledger.settle_cost(reservation, Decimal(0))
                    raise

            def settle(result: Interaction) -> None:
                measured = Decimal(str(result.cout_eur))
                known = (
                    result.state == "done"
                    or result.cost_complete
                    or not calls.unmeasured
                )
                if result.state != "done" and not result.cost_complete:
                    if calls.started and not calls.unmeasured:
                        # A refusal (budget, quota, provider unavailable) or a
                        # failure before the answer, and every tracked provider
                        # call came back answered or refused: the turn pays what
                        # they measured, never the reservation held for the
                        # answer it did not produce (cout_eur may still hold it).
                        measured = calls.measured
                        result.cout_eur = float(measured)
                    elif not calls.started and measured > 0:
                        # No call went through the tracked gateway egress, yet
                        # the turn holds a cost: a path that bypassed the
                        # tracking (or a reservation it never replaced) keeps
                        # that figure, never less (conservative).
                        billing["kind"] = "reserved_upper_bound"
                if not known:
                    # A provider call may have consumed tokens that were never
                    # measured. When every pending call has its own token-and-price
                    # ceiling, the turn pays that sum, capped by the reservation it
                    # already holds; otherwise the whole reservation stays.
                    measured = settle_unknown(
                        measured, calls.pending_bound, reservation.amount
                    )
                    billing["kind"] = "reserved_upper_bound"
                ledger.settle_cost(reservation, measured)
                if key_reservation is not None:
                    # The reservation stays charged ('unknown') only when a provider
                    # call may have consumed unmeasured tokens.
                    request.state.key_store.finish(
                        key_reservation,
                        int(measured * 1000000) if known else None,
                        result.tokens["in"],
                        result.tokens["out"],
                    )

            payload.__dict__["daily_ledger"] = ledger
            payload.__dict__["daily_user"] = user
            payload.__dict__["artifact_owner"] = artifact_owner
            if authenticated_key is not None:
                payload.__dict__["key_subject"] = authenticated_key.subject
            # The interface forwards its own conversation id: a chat that reached
            # Work keeps the same workspace on its later turns.
            native_chat = request.headers.get("x-openwebui-chat-id", "")
            if re.fullmatch(r"[A-Za-z0-9:_-]{1,120}", native_chat):
                payload.__dict__["native_chat_id"] = native_chat
            # Identities matched against the configured test identities
            # (search_guard): test traffic gets its own search cap.
            identities = [
                request.headers.get("x-openwebui-user-email", ""),
                str(payload._project_subject or ""),
            ]
            if authenticated_key is not None:
                identities += [
                    authenticated_key.id,
                    "api-key:" + authenticated_key.id,
                    authenticated_key.subject,
                    authenticated_key.budget_user,
                ]
                # The public prefix of the presented key, never its secret part.
                presented = re.match(
                    r"Bearer (atl_[0-9a-f]{8})_",
                    request.headers.get("authorization", ""),
                )
                if presented:
                    identities.append(presented[1])
            payload.__dict__["search_identities"] = tuple(
                identity for identity in identities if identity
            )
            interface_user = request.headers.get("x-openwebui-user-id", "")
            if authenticated_key is None and interface_user:
                from packages.privacy import elevate
                from services.orchestrator.conversation_privacy import bind

                # The conversation's own level (chosen next to the composer) holds for
                # every call of this request; the organisation minimum is always in
                # force (packages.privacy). Never lowered.
                elevate(
                    await asyncio.to_thread(
                        bind,
                        interface_user,
                        str(payload.__dict__.get("native_chat_id", "")),
                    )
                )
            if payload.__dict__.get("chat_state_dropped"):
                from services.orchestrator import chat_state

                await chat_state.apply(payload)
            item.question = payload.user_text
            if payload.stream:
                streaming = True

                async def budgeted(p: ChatRequest, result: Interaction) -> None:
                    use(calls)
                    try:
                        await process_request(p, result)
                    finally:
                        settle(result)

                return stream_response(payload, item, started, budgeted)
            # What the turn's model calls write (time_cut.py).
            time_cut.current.set(time_cut.Draft())
            try:
                await execute(
                    request,
                    payload,
                    item,
                    max(0, payload.timeout_seconds - (time.monotonic() - started)),
                )
            except TimeoutError:
                # The turn ran into its deadline: an answer, not an error.
                cut = end_by_time(payload, item, time.monotonic() - started)
            finally:
                settle(item)
            if cut is None and item.state != "done":
                if time_cut.by_time(item.erreurs) and payload.project_action != "work":
                    # The loop's own clock or the answer call's share of it.
                    cut = end_by_time(payload, item, time.monotonic() - started)
                else:
                    status = (
                        429
                        if any(e in {"cost", "cost_budget"} for e in item.erreurs)
                        else 502
                        if "provider_error" in item.erreurs
                        else 504
                    )
                    code = "cost_budget" if status == 429 else "request_stopped"
                    detail = item.reponse
    except KeyQuotaError as exc:
        from services.orchestrator.api_key_edge import key_limit_message, limit_reached

        return limit_reached(
            "quota_exceeded", key_limit_message(exc.values), **exc.values
        )
    except PermissionError:
        from services.orchestrator.api_key_edge import error

        return error(401, "unauthorized")
    except ProjectError as exc:
        return public_error(exc)
    except asyncio.CancelledError:
        status, code = 499, "cancelled"
    except GatewayError as exc:
        item.provider_retries += exc.retries
        status, code = exc.status, exc.code
        # The on-demand owned server is starting: the client may retry then.
        retry_after = getattr(exc, "retry_after", None)
        if isinstance(answer := getattr(exc, "answer", None), OwnedServerUnavailable):
            owned_values = {k: v for k, v in answer.fields().items() if k != "code"}
        if guest_configuration_failure(exc):
            logging.getLogger(__name__).error(
                "Configuration failure; variables=%s", configuration_names(exc)
            )
            detail = temporarily_unavailable(
                payload.answer_language if payload else "en"
            )
        else:
            detail = exc.detail
    except BudgetRefusal as exc:
        status, code, detail = (
            429,
            "budget_limit",
            (
                maintenance_message(exc.lang)
                if exc.category == "maintenance"
                else exc.message
            ),
        )
        if payload is not None and payload.stream:

            async def refusal() -> AsyncIterator[str]:
                yield (
                    "data: "
                    + json.dumps(
                        {
                            "object": "chat.completion.chunk",
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {"content": detail},
                                    "finish_reason": "stop",
                                }
                            ],
                        }
                    )
                    + "\n\n"
                )
                yield "data: [DONE]\n\n"

            response = StreamingResponse(
                refusal(), status_code=429, media_type="text/event-stream"
            )
            if experiment_applied:
                response.headers[APPLIED_HEADER] = ",".join(experiment_applied)
            return response
    except LimitError as exc:
        status, code, detail = (
            (429 if exc.unit in {"microEUR", "micro EUR"} else 502),
            exc.code,
            exc.detail,
        )
    except TimeoutError:
        status, code = 504, "timeout"
        limit = (
            5.0 if payload is None else payload.timeout_seconds + item.startup_seconds
        )
        detail = f"Timeout: {time.monotonic() - started:.3f} seconds elapsed, limit {limit:.3f} seconds"
    except Exception as exc:
        # Never reflect provider/transport exception text into logs or the client.
        status, code = 502, "provider_error"
        logging.getLogger(__name__).exception("chat endpoint failed")
        if guest_configuration_failure(exc):
            logging.getLogger(__name__).error(
                "Configuration failure; variables=%s", configuration_names(exc)
            )
            detail = temporarily_unavailable(
                payload.answer_language if payload else "en"
            )
    finally:
        if code:
            item.erreurs.append(code)
            item.state, item.reponse = "error", detail
            item.rejection = {"code": code, "message": detail}
        if not streaming:
            item.latence_ms["total"] = (time.monotonic() - started) * 1000
            write_interaction(
                item,
                Path(os.environ.get("ATLAS_INTERACTION_DIR", "BRAIN/interactions")),
            )
    if code:
        from packages.user_errors import (
            DEADLINE_STOPS,
            PROVIDER_FAILURES,
            STOP_CATEGORIES,
            public_message,
        )

        # A failure reads as a sentence for people, never the loop's stop
        # summary or a bare code; the record keeps the summary, the client the
        # code and the stop reason (staging -139).
        reason = next(
            (
                e
                for e in reversed(item.erreurs)
                if e in STOP_CATEGORIES or e in DEADLINE_STOPS or e in PROVIDER_FAILURES
            ),
            None,
        )
        detail = public_error_detail(detail)
        if status >= 500:
            language = payload.answer_language if payload else "en"
            detail = public_message(code, detail, language, reason)
        return JSONResponse(
            {
                "error": {
                    "message": detail or code,
                    # A spending limit says so in a type coding clients stop on
                    # (api_key_edge.LIMIT_TYPE), never as a retryable 429.
                    "type": "usage_limit_reached" if code == "budget_limit" else code,
                    "code": code,
                    **owned_values,
                },
                "atlas": {
                    "context": item.context_samples[-1]
                    if item.context_samples
                    else None,
                    "context_samples": item.context_samples,
                    "context_manifest": item.context_manifest,
                    "cost_eur": item.cout_eur,
                    "cost_kind": billing["kind"],
                    "provider_retries": item.provider_retries,
                    **({"stop_reason": reason} if reason else {}),
                },
            },
            status_code=status,
            headers={"Retry-After": str(retry_after)} if retry_after else None,
        )
        if experiment_applied:
            response.headers[APPLIED_HEADER] = ",".join(experiment_applied)
        return response
    usage = {
        "prompt_tokens": item.tokens["in"],
        "completion_tokens": item.tokens["out"],
        "total_tokens": sum(item.tokens.values()),
    }
    assert payload is not None
    base = {"id": item.request_id, "created": int(time.time()), "model": payload.model}
    from packages.user_errors import without_diagnostics

    # A finished answer never carries a diagnostic written for the logs; an
    # error body above keeps its measured stop (D5).
    from services.orchestrator.narration import without_internal
    from services.orchestrator.source_truth import closed_folds

    # Every fold the answer opens is closed (service blocks stay well-formed).
    item.reponse = closed_folds(item.reponse)
    answer = without_internal(without_diagnostics(item.reponse))
    if item.reponse.strip() and not answer:
        from packages.user_errors import stop_answer

        answer = str(stop_answer("protocol_completion_limit", payload.answer_language))
    message = {"role": "assistant", "content": answer}
    if item.reasoning:
        message["reasoning_content"] = item.reasoning
    return JSONResponse(
        {
            **base,
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    # A time cut is told apart from a finished answer.
                    "finish_reason": "length" if cut else "stop",
                }
            ],
            "usage": usage,
            "atlas": {
                **({"cut": cut} if cut else {}),
                "steps": item.steps,
                "sources": visible_sources(item),
                "deadline_seconds": payload.timeout_seconds,
                "attachment_ceiling_eur": float(reserve),
                "hierarchical": any(
                    d.get("hierarchical_synthesis") for d in item.documents
                ),
                "context": item.context_samples[-1] if item.context_samples else None,
                "context_samples": item.context_samples,
                "context_manifest": item.context_manifest,
                "images": item.images,
                "files": item.files,
                "skills_loaded": item.skills_loaded,
                "terminal_commands": item.terminal_commands,
                "terminal_failed_commands": item.terminal_failed_commands,
                "uploaded_images": item.uploaded_images,
                **(
                    {"connector_approvals": payload._connector_approvals}
                    if payload._connector_approvals
                    else {}
                ),
                "reasoning_effort": item.reasoning_effort,
                "max_output_tokens": payload.max_tokens,
                "cost_eur": item.cout_eur,
                "cost_kind": billing["kind"],
                "provider_model": item.provider_model,
                "reasoning_retried": item.reasoning_retried,
                "provider_fallback": item.provider_fallback,
                "status": json.loads(Path("prompts/activity-labels.json").read_text())[
                    payload.status_language
                ]["reasoning_fallback"]
                if item.reasoning_retried
                else turn_substitution(
                    item.provider_fallback,
                    item.provider_model,
                    payload.status_language,
                ),
                "reasoning": {
                    "collapsed": True,
                    "trace_tokens": item.trace_tokens,
                    "answer_tokens": item.answer_tokens,
                    "estimated": item.token_split_estimated,
                },
            },
        }
    )
    if experiment_applied:
        response.headers[APPLIED_HEADER] = ",".join(experiment_applied)
    reset_experiment()
    return response
