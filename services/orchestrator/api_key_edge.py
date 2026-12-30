"""REQ-KEY-03/04: isolated Bearer edge; browser authentication remains unchanged."""

import asyncio
import base64
from contextvars import ContextVar
from decimal import Decimal
import json
import os
from uuid import UUID
import logging
from collections.abc import Awaitable, Callable

import aiohttp
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from packages import privacy
from packages.profiles import default_profile, PROFILES, selectable_profile
from services.orchestrator.api_key_messages import install as install_messages
from services.orchestrator.api_keys import (
    ALL_SCOPES,
    Principal,
    Store,
    KeyQuotaError,
    configured_store,
)
from services.orchestrator.code_ui import project_mode
from services.orchestrator.daily_budget import (
    BudgetRefusal,
    CostReservation,
    DailyLedger,
)
from services.orchestrator.experiments import APPLIED_HEADER, bind, reset
from services.orchestrator.project_ui import broker_identity
from services.retrieval.project_identity import ProjectError

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
key_call: ContextVar[bool] = ContextVar("atlas_key_call", default=False)


def error(status: int, code: str, **values: object) -> JSONResponse:
    return JSONResponse(
        {"error": {"type": code, "code": code, "message": code, **values}},
        status_code=status,
        headers={
            "Cache-Control": "no-store",
            **({"WWW-Authenticate": "Bearer"} if status == 401 else {}),
        },
    )


# A spending or request limit that cannot pass before it resets. Coding clients
# built on OpenAI's Codex stop at once on this type, with "You've hit your usage
# limit", where a plain 429 made them report "exceeded retry limit" and nothing
# else (measured with codex-cli 0.153; ElixirOffice report 2026-12-01). The
# code stays the Atlas one; the message says which limit, how far, and when it resets.
LIMIT_TYPE = "usage_limit_reached"


def request_limit(values: dict[str, object]) -> bool:
    """True when the key's daily request count, not a budget, refused the call."""
    requests, daily = values.get("requests"), values.get("daily_requests")
    return (
        isinstance(requests, (int, float))
        and isinstance(daily, (int, float))
        and daily > 0
        and requests >= daily
    )


def limit_reached(code: str, message: str, **values: object) -> JSONResponse:
    # A spent budget (the key's daily or weekly euros, the instance's own limit) is
    # 402 Payment Required: no client retries it, whatever it does with a 429
    # (owner decision 2026-12-07, after coding runs kept retrying a 429 until they
    # died). A daily request count stays 429, with the same type and message.
    status = 429 if request_limit(values) else 402
    return JSONResponse(
        {"error": {"type": LIMIT_TYPE, "code": code, "message": message, **values}},
        status_code=status,
        headers={"Cache-Control": "no-store"},
    )


def key_limit_message(values: dict[str, object]) -> str:
    """Which limit of the key refused the call, in plain words, with its reset."""

    def number(name: str) -> int:
        value = values.get(name)
        return int(value) if isinstance(value, (int, float)) else 0

    def euros(name: str) -> str:
        return f"{number(name) / 1_000_000:.2f}"

    requests, daily_requests = number("requests"), number("daily_requests")
    if daily_requests and requests >= daily_requests:
        return (
            f"This API key reached its daily request limit ({requests} of "
            f"{daily_requests}). It resets at 00:00 UTC."
        )
    daily, weekly = number("daily_micro_eur"), number("weekly_micro_eur")
    spent = number("charged_micro_eur") + number("reserved_micro_eur")
    if daily and spent > daily:
        return (
            f"This API key's daily budget is used up ({euros('charged_micro_eur')} "
            f"of {euros('daily_micro_eur')} EUR). It resets at 00:00 UTC."
        )
    if weekly:
        return (
            f"This API key's weekly budget is used up "
            f"({euros('weekly_charged_micro_eur')} of {euros('weekly_micro_eur')} EUR). "
            "It resets on Monday at 00:00 UTC."
        )
    return "This API key reached one of its limits."


def budget_limit(exc: BudgetRefusal) -> JSONResponse:
    """The instance's own spending limit, with its message and reset."""
    return limit_reached(
        "budget_limit",
        exc.message,
        used=str(exc.used),
        limit=str(exc.limit),
        category=exc.category,
    )


# Why a known key is refused, in words its user can act on.
KEY_STATES = {
    "expired": (
        "This API key has expired: it was not used for a long time. Ask the "
        "administrator of this Atlas instance to extend it; the key itself stays the same."
    ),
    "revoked": "This API key was revoked. Ask the administrator of this Atlas instance for a new key.",
}


def privacy_refusal(exc: privacy.PrivacyRefusal) -> JSONResponse:
    """A permanent privacy refusal: 403 with its code, feature and level (no retry)."""
    body = exc.body()
    return error(
        exc.status,
        exc.code,
        message=body["message"],
        feature=body["feature"],
        level=body["level"],
    )


def apply_privacy(request: Request, asked: object) -> JSONResponse | None:
    """Raise the request's privacy level to ``asked`` (header or body ``privacy``).

    The applied level is the highest of the organisation minimum, the key's default and
    every value the request gives; it is never lowered. Unknown values are refused (400);
    Enhanced is refused where the operator has not enabled it (403).
    """
    try:
        level = privacy.parse(asked)
    except privacy.InvalidPrivacyLevel as exc:
        return error(400, exc.code, message=exc.message)
    if level is not None and not privacy.offered(level):
        return privacy_refusal(privacy.PrivacyRefusal("pseudonymisation", level))
    request.state.privacy = privacy.highest(
        getattr(request.state, "privacy", None), level, privacy.minimum()
    )
    # Every provider call made for this request checks this level (packages.privacy).
    privacy.elevate(request.state.privacy)
    return None


def body_privacy(request: Request, raw: object) -> JSONResponse | None:
    """The body's own ``privacy`` field; removed so it never reaches a provider."""
    if not isinstance(raw, dict) or "privacy" not in raw:
        return None
    return apply_privacy(request, raw.pop("privacy"))


def project_organization(org_id: str) -> bool:
    """Project organizations have UUID ids; keys of the pre-project instance organization
    (for example "stable") are not tied to project membership."""
    try:
        UUID(org_id)
    except ValueError:
        return False
    return True


async def check_member(principal: Principal) -> str | None:
    # Measured 2026-11-01: turning project mode on rejected every existing key of the
    # guest instance (org "stable") with 422, because they were checked as project members.
    if not project_mode() or not project_organization(principal.org_id):
        return None
    async with aiohttp.ClientSession(
        trust_env=False, timeout=aiohttp.ClientTimeout(total=10)
    ) as client:
        try:
            resolved = await broker_identity(
                client, principal.subject, principal.org_id, None
            )
        except ProjectError as exc:
            if exc.status in {401, 403, 404}:
                raise PermissionError("inactive_member") from None
            raise
    # This token comes directly from our authenticated broker, never from the caller.
    token = resolved["identity"]
    payload = token.split(".")[0]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    if (
        claims["member"] != principal.member_id
        or claims["subject"] != principal.subject
        or claims["org"] != principal.org_id
    ):
        raise PermissionError("member_mismatch")
    return str(token)


@app.middleware("http")
async def authenticate(
    request: Request, next_call: Callable[[Request], Awaitable[Response]]
) -> Response:
    store: Store | None = None
    principal: Principal | None = None
    try:
        bearer = request.headers.get("authorization", "")
        if "authorization" not in request.headers:
            bearer = "Bearer " + request.headers.get("x-api-key", "")
        if (
            any(
                len(request.headers.getlist(header)) > 1
                for header in ("authorization", "x-api-key")
            )
            or not bearer.startswith("Bearer atl_")
            or "cookie" in request.headers
            or "origin" in request.headers
        ):
            logging.getLogger("atlas.api_keys").info(
                json.dumps({"event": "failure", "reason": "invalid_key_request"})
            )
            return error(401, "invalid_key_request")
        store = configured_store()
        principal = store.resolve(
            bearer[7:], request.client.host if request.client else ""
        )
        if store.policy(principal.org_id)["mode"] == "off":
            raise PermissionError("policy_denied")
        request.state.scoped_identity = await check_member(principal)
        request.state.api_key = principal
        request.state.key_store = store
        if any(
            name in request.headers for name in ("x-atlas-project", "atlas-project")
        ):
            store.audit(
                "failure", principal.id, reason="scope", missing_scope="project"
            )
            return scope_refusal("project")
        # A processing option, not an identity assertion: read it before the strip below.
        request.state.context_trim = (
            request.headers.get("x-atlas-context-trim", "").lower() == "on"
        )
        # Strict privacy: how long the client accepts to wait for the owned server
        # to start (X-Atlas-Owned-Wait, owned_wait.py), read before the strip below.
        from services.orchestrator.owned_wait import requested_wait

        request.state.owned_wait = requested_wait(request.headers)
        request.state.privacy = privacy.highest(principal.privacy)
        refused = apply_privacy(request, request.headers.get("x-atlas-privacy"))
        if refused is not None:
            return refused
        experiment_applied = bind(
            request.headers.get("x-atlas-experiment", ""),
            (
                principal.id,
                "api-key:" + principal.id,
                principal.subject,
                principal.budget_user,
            ),
        )
        # Discard every client identity assertion, including the user budget selector.
        request.scope["headers"] = [
            (name, value)
            for name, value in request.scope["headers"]
            if not name.lower().startswith(
                (b"x-atlas-", b"x-openwebui-", b"x-forwarded-")
            )
        ] + [(b"x-openwebui-user-id", principal.budget_user.encode())]
        if hasattr(request, "_headers"):
            del request._headers
        response = await next_call(request)
        response.headers["Cache-Control"] = "no-store"
        if experiment_applied:
            response.headers[APPLIED_HEADER] = ",".join(experiment_applied)
        # The level this request was served at (raised by the body field if any).
        response.headers[privacy.APPLIED_HEADER] = request.state.privacy
        reset()
        return response
    except PermissionError as exc:
        if store is not None and principal is not None:
            store.audit("failure", principal.id, reason="member_authentication")
        # An expired or revoked key says so: a bare 401 sent the T490 owner
        # looking for a lost key for three days (2026-12-01).
        if principal is None and str(exc) in KEY_STATES:
            return error(401, f"key_{exc}", message=KEY_STATES[str(exc)])
        return error(401, "unauthorized")
    except ProjectError as exc:
        return error(exc.status, str(exc.body["error"]))
    except (ValueError, KeyError, OSError, aiohttp.ClientError, TimeoutError):
        return error(503, "key_service_unavailable")


# What each scope serves, named in a refusal so the caller knows what to change.
SCOPE_USES = {
    "assistant": "the Atlas assistant (model atlas and its profiles)",
    "model": "direct models (atlas-dev, atlas-code-fast, atlas-chat, the dated aliases and the "
    "precise ids of GET /models), embeddings, speech and transcription",
}


def scope_refusal(scope: str, principal: Principal | None = None) -> JSONResponse:
    """403 insufficient_scope with a message that says what is missing and how to fix it."""
    if scope == "project":
        return error(
            403,
            "insufficient_scope",
            message="Project fields and headers (project, conversation, files, work "
            "sessions) are not available to API keys; send the conversation itself.",
            missing_scope="project",
        )
    return error(
        403,
        "insufficient_scope",
        message=f"This API key is restricted: it lacks the {scope} scope needed for "
        f"{SCOPE_USES[scope]}. Keys get every scope unless restricted when created; "
        "create a key without a scope restriction, or ask your administrator.",
        param="model",
        missing_scope=scope,
        **({"key_scopes": list(principal.scopes)} if principal is not None else {}),
    )


def require(request: Request, scope: str) -> Response | None:
    principal: Principal = request.state.api_key
    if scope in principal.scopes:
        return None
    request.state.key_store.audit(
        "failure", principal.id, reason="scope", missing_scope=scope
    )
    return scope_refusal(scope, principal)


def model_names(request: Request, scopes: tuple[str, ...] | None = None) -> list[str]:
    from api_routing import PUBLIC_MODELS, pinned_models

    if scopes is None:
        scopes = request.state.api_key.scopes
    # Assistant names keep the full Atlas assistant (tools, search, memory).
    names = []
    if "assistant" in scopes:
        names.extend(["atlas", *PROFILES])
    if "model" in scopes:
        names.extend([*PUBLIC_MODELS, *pinned_models(), EMBEDDING_MODEL])
        if tts_configured():
            names.append(TTS_MODEL)
        if transcription_configured():
            names.append(TRANSCRIPTION_MODEL)
    return names


def messages_client(request: Request) -> bool:
    from packages.api_content import messages_protocol

    # Messages-format clients get model objects in that format.
    return messages_protocol(request.headers)


def openai_model(name: str) -> dict[str, object]:
    from api_routing import EFFORTS, PUBLIC_MODELS, pinned_target

    pinned = pinned_target(name)
    return {
        "id": name,
        "object": "model",
        "created": 0,
        "owned_by": name.split("/", 1)[0] if pinned is not None else "atlas",
        **({"reasoning_efforts": list(EFFORTS)} if name in PUBLIC_MODELS else {}),
    }


def messages_model(name: str) -> dict[str, object]:
    return {
        "type": "model",
        "id": name,
        "display_name": name,
        "created_at": "1970-01-01T00:00:00Z",
    }


@app.get("/models", response_model=None)
def models(request: Request) -> Response | dict[str, object]:
    names = model_names(request)
    if not messages_client(request):
        return {"object": "list", "data": [openai_model(name) for name in names]}
    # Messages-format lists are paginated with limit, after_id and before_id.
    query = request.query_params
    try:
        limit = int(query.get("limit", "20"))
    except ValueError:
        limit = 0
    if not 1 <= limit <= 1000:
        return messages_error(400, "invalid_request_error", "limit: 1 to 1000")
    start, stop = 0, len(names)
    if "after_id" in query and query["after_id"] in names:
        start = names.index(query["after_id"]) + 1
    if "before_id" in query and query["before_id"] in names:
        stop = names.index(query["before_id"])
        start = max(start, stop - limit)
    page = names[start:stop][:limit]
    return {
        "data": [messages_model(name) for name in page],
        "has_more": start + len(page) < stop,
        "first_id": page[0] if page else None,
        "last_id": page[-1] if page else None,
    }


@app.get("/models/{model_id}", response_model=None)
def model(model_id: str, request: Request) -> Response | dict[str, object]:
    if model_id not in model_names(request):
        missing = next(
            (
                scope
                for scope in ALL_SCOPES
                if model_id in model_names(request, (scope,))
            ),
            None,
        )
        refused = require(request, missing) if missing is not None else None
        if refused is not None:
            # A model that exists but that this restricted key cannot use.
            if messages_client(request):
                detail = json.loads(bytes(refused.body))["error"]
                return messages_error(403, "permission_error", detail["message"])
            return refused
        message = f"The model {model_id!r} does not exist"
        if messages_client(request):
            return messages_error(404, "not_found_error", message)
        return JSONResponse(
            {
                "error": {
                    "message": message,
                    "type": "invalid_request_error",
                    "param": None,
                    "code": "model_not_found",
                }
            },
            status_code=404,
        )
    if messages_client(request):
        return messages_model(model_id)
    return openai_model(model_id)


def messages_error(status: int, kind: str, message: str) -> Response:
    return JSONResponse(
        {"type": "error", "error": {"type": kind, "message": message}},
        status_code=status,
    )


@app.get("/usage")
def usage(request: Request) -> dict[str, object]:
    return dict(request.state.key_store.usage(request.state.api_key.id))


@app.get("/images/{key}")
def image(request: Request, key: str) -> Response:
    """A picture made for this key. Anybody else's is not found, like no picture."""
    from services.orchestrator import image_store

    if not image_store.made_for_key(key, request.state.api_key.subject):
        return Response(status_code=404)
    return image_store.generated_image(key)


@app.get("/images/svg/{key}")
def svg_image(request: Request, key: str, download: bool = False) -> Response:
    from services.orchestrator import image_store

    if not image_store.made_for_key(key, request.state.api_key.subject):
        return Response(status_code=404)
    return image_store.generated_svg(key, download)


@app.get("/images/picture/{set_id}/{number}")
def picture(request: Request, set_id: str, number: int) -> Response:
    """One proposal of a picture set, chosen by opening it, as in the interface."""
    from services.orchestrator import image_store
    from services.orchestrator.pictures import routes, store

    found = store.load(set_id) if store.SET_ID.fullmatch(set_id) else None
    if found is None or not 1 <= number <= len(found.candidates):
        return Response(status_code=404)
    key = found.candidates[number - 1].image_key
    if not image_store.made_for_key(key, request.state.api_key.subject):
        return Response(status_code=404)
    return routes.chosen_picture(set_id, number, image_store.API_PATH)


@app.post("/chat/completions")
async def chat(request: Request) -> Response:
    body = bytearray()
    try:
        async with asyncio.timeout(5):
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > 32 * 1024 * 1024:
                    return error(
                        413, "body_limit", measured=len(body), limit=32 * 1024 * 1024
                    )
        raw = json.loads(body)
    except (ValueError, TimeoutError):
        return error(400, "invalid_request")
    if not isinstance(raw, dict):
        return error(400, "invalid_request")
    if (refused := body_privacy(request, raw)) is not None:
        return refused
    if (
        any(
            raw.get(name)
            for name in (
                "org_id",
                "project_id",
                "atlas_project",
                "conversation_id",
                "file_version_ids",
                "work_session_id",
                "code_mode",
                "code_session_id",
                "location_ref",
                "cancel_id",
            )
        )
        or raw.get("project_action", "chat") != "chat"
    ):
        request.state.key_store.audit(
            "failure", request.state.api_key.id, reason="scope", missing_scope="project"
        )
        return scope_refusal("project")
    from api_routing import select_public_model
    from services.orchestrator.dev_inference import chat as raw_chat

    # Without a model every key gets the Atlas assistant: the default never depends on the key.
    default = "atlas"
    name = raw.get("model", default)
    if not isinstance(name, str):
        return error(400, "invalid_model")
    if name == "atlas" or selectable_profile(name):
        # The Atlas assistant itself is not a routed usage: keep its own path.
        missing = require(request, "assistant")
        if missing is not None:
            return missing
        from services.orchestrator.api_limits import capped_chat, chat_limit, refusal

        if (limited := refusal(raw, "chat", name)) is not None:
            return limited
        output_format = raw.get("response_format")
        if (
            isinstance(output_format, dict)
            and output_format.get("type", "text") != "text"
        ):
            # The assistant answers in prose with its own tools: it cannot
            # guarantee a JSON format, so refuse instead of returning free text.
            return error(
                400,
                "unsupported_parameter",
                param="response_format",
                message=str(output_format.get("type"))
                + " is not supported by "
                + name
                + "; use atlas-chat, atlas-code or atlas-dev",
            )
        try:
            # The caller's limit caps the final answer; the assistant's internal
            # calls (routing, tools, research) keep their own output budget.
            limit = chat_limit(raw)
        except ValueError as exc:
            return error(400, "invalid_request", param=str(exc))
        if name == "atlas":
            raw["model"] = default_profile()
        # A profile the client names is the one that answers (takeover.py).
        request.state.profile_named = name != "atlas"
        raw["atlas_ui"] = False
        request._body = json.dumps(raw).encode()
        from services.orchestrator.chat_api import chat as assistant_chat

        # The answer names the model the caller asked for, as GET /models lists it.
        return capped_chat(await assistant_chat(request), name, limit)
    try:
        public_model = select_public_model(name)
    except ValueError:
        return error(400, "invalid_model")
    missing = require(request, "model")
    if missing is not None:
        return missing
    from services.orchestrator.api_limits import refusal

    if (limited := refusal(raw, "chat", name)) is not None:
        return limited
    raw["model"] = "raw/public-routing"
    request._body = json.dumps(raw).encode()
    request.state.store = ModelAccounting(
        request.state.key_store, request.state.api_key
    )
    request.state.developer = request.state.api_key.id
    try:
        return await raw_chat(
            request, raw_model="raw/public-routing", public_model=public_model
        )
    except BudgetRefusal as exc:
        return budget_limit(exc)


EMBEDDING_MODEL = "atlas-embed"
TTS_MODEL = "atlas-tts"
TTS_MAX_INPUT_CHARS = 12000
TTS_MAX_BODY_BYTES = 64 * 1024
TTS_MICRO_EUR_PER_CHARACTER = 1


def tts_url() -> str:
    """Base URL of the local speech service; empty when speech is not enabled here."""
    return os.environ.get("ATLAS_TTS_URL", "").rstrip("/")


def tts_configured() -> bool:
    return bool(tts_url())


@app.post("/embeddings")
async def embeddings(request: Request) -> Response:
    """OpenAI-format embeddings (API parity, phase 2); any model name is served by atlas-embed."""
    import embeddings as gateway_embeddings

    missing = require(request, "model")
    if missing is not None:
        return missing
    # Read with a bound, as the chat route does: a body is never held unbounded in memory.
    body = bytearray()
    try:
        async with asyncio.timeout(5):
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > gateway_embeddings.MAX_BODY_BYTES:
                    return error(
                        413,
                        "body_limit",
                        measured=len(body),
                        limit=gateway_embeddings.MAX_BODY_BYTES,
                    )
        raw = json.loads(body)
    except (ValueError, TimeoutError):
        return error(400, "invalid_request")
    if not isinstance(raw, dict):
        return error(400, "invalid_request")
    if (refused := body_privacy(request, raw)) is not None:
        return refused
    unknown = set(raw) - {"model", "input", "encoding_format", "dimensions", "user"}
    if unknown:
        return error(
            400,
            "invalid_request",
            message="unsupported field: " + ", ".join(sorted(unknown))[:200],
        )
    texts = raw.get("input")
    if isinstance(texts, str):
        texts = [texts]
    if (
        not isinstance(texts, list)
        or not texts
        or not all(isinstance(text, str) and text for text in texts)
    ):
        return error(
            400,
            "invalid_request",
            message="input: a non-empty string or list of non-empty strings "
            "(token arrays are not supported)",
        )
    if len(texts) > gateway_embeddings.MAX_INPUTS:
        return error(
            400,
            "input_limit",
            measured=len(texts),
            limit=gateway_embeddings.MAX_INPUTS,
            unit="inputs",
        )
    total = sum(len(text.encode()) for text in texts)
    if total > gateway_embeddings.MAX_TOTAL_BYTES:
        return error(
            400,
            "input_limit",
            measured=total,
            limit=gateway_embeddings.MAX_TOTAL_BYTES,
            unit="bytes",
        )
    longest = max(len(text.encode()) for text in texts)
    if longest > gateway_embeddings.MAX_INPUT_BYTES:
        return error(
            400,
            "context_exceeded",
            measured=longest,
            limit=gateway_embeddings.MAX_INPUT_BYTES,
            unit="bytes",
        )
    encoding = raw.get("encoding_format", "float")
    dimensions = raw.get("dimensions")
    if encoding not in ("float", "base64") or (
        dimensions is not None
        and (type(dimensions) is not int or not 32 <= dimensions <= 4096)
    ):
        return error(
            400,
            "invalid_request",
            message="encoding_format: float or base64; dimensions: 32 to 4096",
        )
    if not privacy.allows("embeddings"):
        return privacy_refusal(privacy.refusal("embeddings"))
    store = ModelAccounting(request.state.key_store, request.state.api_key)
    developer = request.state.api_key.id
    try:
        request_id = store.reserve(developer, gateway_embeddings.estimated_micro(texts))
    except BudgetRefusal as exc:
        return budget_limit(exc)
    except KeyQuotaError as exc:
        return limit_reached(
            "quota_exceeded", key_limit_message(exc.values), **exc.values
        )
    except (PermissionError, ValueError):
        return error(429, "quota_exceeded")
    try:
        result = await gateway_embeddings.embed(
            texts, dimensions=dimensions, encoding=encoding, timeout=120
        )
    except (RuntimeError, OSError, TimeoutError, aiohttp.ClientError):
        store.finish(request_id, 0)
        return error(502, "provider_error")
    store.finish(request_id, result["cost_micro"], result["tokens"], 0)
    logging.getLogger("atlas.api").info(
        json.dumps(
            {
                "event": "api_embeddings",
                "key": developer,
                "inputs": len(texts),
                "tokens": result["tokens"],
            }
        )
    )
    return JSONResponse(
        {
            "object": "list",
            "data": [
                {"object": "embedding", "index": index, "embedding": vector}
                for index, vector in enumerate(result["vectors"])
            ],
            "model": EMBEDDING_MODEL,
            "usage": {
                "prompt_tokens": result["tokens"],
                "total_tokens": result["tokens"],
            },
        }
    )


def not_stored(kind: str) -> JSONResponse:
    from services.orchestrator.dev_input import STORAGE_MESSAGE

    return JSONResponse(
        {
            "error": {
                "message": STORAGE_MESSAGE,
                "type": "invalid_request_error",
                "param": None,
                "code": "storage_not_supported",
                "object": kind,
            }
        },
        status_code=404,
    )


@app.post("/audio/speech")
async def speech(request: Request) -> Response:
    """OpenAI-format speech synthesis, served by the local speech service."""
    missing = require(request, "model")
    if missing is not None:
        return missing
    body = bytearray()
    try:
        async with asyncio.timeout(5):
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > TTS_MAX_BODY_BYTES:
                    return error(
                        413, "body_limit", measured=len(body), limit=TTS_MAX_BODY_BYTES
                    )
        raw = json.loads(body)
    except (ValueError, TimeoutError):
        return error(400, "invalid_request")
    if not isinstance(raw, dict):
        return error(400, "invalid_request")
    unknown = set(raw) - {
        "model",
        "input",
        "voice",
        "response_format",
        "speed",
        "instructions",
    }
    if unknown:
        return error(
            400,
            "invalid_request",
            message="unsupported field: " + ", ".join(sorted(unknown))[:200],
        )
    text = raw.get("input")
    if not isinstance(text, str) or not text:
        return error(400, "invalid_request", message="input: a non-empty string")
    if len(text) > TTS_MAX_INPUT_CHARS:
        return error(
            400,
            "input_limit",
            measured=len(text),
            limit=TTS_MAX_INPUT_CHARS,
            unit="characters",
        )
    response_format = raw.get("response_format", "mp3")
    if response_format not in {"mp3", "wav"}:
        return error(400, "invalid_request", message="response_format: mp3 or wav")
    speed = raw.get("speed", 1.0)
    if speed != 1.0:
        return error(400, "invalid_request", message="speed: only 1.0 is supported")
    if "instructions" in raw:
        return error(
            400,
            "invalid_request",
            message="instructions are not supported",
        )
    if not tts_configured():
        return error(503, "tts_unavailable")
    store = ModelAccounting(request.state.key_store, request.state.api_key)
    developer = request.state.api_key.id
    try:
        request_id = store.reserve(developer, len(text) * TTS_MICRO_EUR_PER_CHARACTER)
    except BudgetRefusal as exc:
        return budget_limit(exc)
    except KeyQuotaError as exc:
        return limit_reached(
            "quota_exceeded", key_limit_message(exc.values), **exc.values
        )
    except (PermissionError, ValueError):
        return error(429, "quota_exceeded")
    try:
        async with aiohttp.ClientSession(
            trust_env=False, timeout=aiohttp.ClientTimeout(total=120)
        ) as client:
            async with client.post(
                tts_url() + "/v1/audio/speech",
                json={
                    "model": TTS_MODEL,
                    "input": text,
                    "response_format": response_format,
                },
            ) as upstream:
                if 400 <= upstream.status < 500:
                    # The service refused the text itself (nothing speakable): the
                    # caller's input, not an outage.
                    store.finish(request_id, 0)
                    return error(
                        400, "invalid_request", message="input has no speakable text"
                    )
                if upstream.status != 200:
                    store.finish(request_id, 0)
                    return error(503, "tts_unavailable")
                audio = await upstream.read()
                voice = upstream.headers.get("X-Atlas-TTS-Voice", "")
    except (OSError, TimeoutError, aiohttp.ClientError):
        store.finish(request_id, 0)
        return error(503, "tts_unavailable")
    store.finish(request_id, len(text) * TTS_MICRO_EUR_PER_CHARACTER, 0, 0)
    logging.getLogger("atlas.api").info(
        json.dumps({"event": "api_speech", "key": developer, "characters": len(text)})
    )
    return Response(
        audio,
        media_type="audio/wav" if response_format == "wav" else "audio/mpeg",
        headers={"X-Atlas-TTS-Voice": voice},
    )


TRANSCRIPTION_MODEL = "atlas-transcribe"
# Room for the form fields and part headers around a file of the maximum size.
TRANSCRIPTION_FORM_OVERHEAD = 64 * 1024
TRANSCRIPTION_FIELDS = {
    "file",
    "model",
    "language",
    "response_format",
    "prompt",
    "temperature",
    "timestamp_granularities",
    "timestamp_granularities[]",
}


def transcription_configured() -> bool:
    import transcription as gateway_transcription

    return gateway_transcription.configured()


FormPart = tuple[str | None, str, bytes]


def form_parts(content_type: str, body: bytes) -> dict[str, list[FormPart]]:
    """Parts of a multipart/form-data body by field name: (filename, content type, data)."""
    from email.message import Message

    header = Message()
    header["content-type"] = content_type
    boundary = header.get_param("boundary")
    if header.get_content_type() != "multipart/form-data" or not isinstance(
        boundary, str
    ):
        raise ValueError("not_multipart")
    sections = body.split(b"--" + boundary.encode())
    if len(sections) < 3 or not sections[-1].startswith(b"--"):
        raise ValueError("malformed_multipart")
    parts: dict[str, list[FormPart]] = {}
    for section in sections[1:-1]:
        if not section.startswith(b"\r\n") or not section.endswith(b"\r\n"):
            raise ValueError("malformed_multipart")
        head, separator, data = section[2:-2].partition(b"\r\n\r\n")
        if not separator:
            raise ValueError("malformed_multipart")
        headers = Message()
        for line in head.decode("utf-8").split("\r\n"):
            name, colon, value = line.partition(":")
            if not colon:
                raise ValueError("malformed_multipart")
            headers[name.strip()] = value.strip()
        disposition = headers.get("content-disposition", "")
        field = headers.get_param("name", header="content-disposition")
        if not disposition.lower().startswith("form-data") or not isinstance(
            field, str
        ):
            raise ValueError("malformed_multipart")
        filename = headers.get_param("filename", header="content-disposition")
        kind = headers.get("content-type", "application/octet-stream")
        parts.setdefault(field, []).append(
            (filename if isinstance(filename, str) else None, str(kind), data)
        )
    return parts


def transcription_text(parts: dict[str, list[FormPart]], name: str) -> str | None:
    """A single plain text field, or None when absent."""
    if name not in parts:
        return None
    if len(parts[name]) != 1 or parts[name][0][0] is not None:
        raise ValueError(name)
    try:
        return parts[name][0][2].decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(name) from None


@app.post("/audio/transcriptions")
async def transcriptions(request: Request) -> Response:
    """OpenAI-format speech to text through the gateway transcription provider."""
    import transcription as gateway_transcription

    missing = require(request, "model")
    if missing is not None:
        return missing
    limit = gateway_transcription.MAX_FILE_BYTES + TRANSCRIPTION_FORM_OVERHEAD
    # Bounded read, as the other routes; uploads of 25 MB get a longer deadline.
    body = bytearray()
    try:
        async with asyncio.timeout(120):
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > limit:
                    return error(413, "body_limit", measured=len(body), limit=limit)
        parts = form_parts(request.headers.get("content-type", ""), bytes(body))
    except (ValueError, UnicodeDecodeError, TimeoutError):
        return error(
            400,
            "invalid_request",
            message="a multipart/form-data body with a file field is required",
        )
    del body
    unknown = set(parts) - TRANSCRIPTION_FIELDS
    if unknown:
        return error(
            400,
            "invalid_request",
            message="unsupported field: " + ", ".join(sorted(unknown))[:200],
        )
    files = parts.get("file", [])
    if len(files) != 1 or not files[0][2]:
        return error(
            400, "invalid_request", message="file: exactly one non-empty audio file"
        )
    filename, file_type, audio = files[0]
    if len(audio) > gateway_transcription.MAX_FILE_BYTES:
        return error(
            413,
            "body_limit",
            measured=len(audio),
            limit=gateway_transcription.MAX_FILE_BYTES,
            unit="bytes",
        )
    if "prompt" in parts:
        return error(400, "invalid_request", message="prompt is not supported")
    try:
        language = transcription_text(parts, "language")
        response_format = transcription_text(parts, "response_format") or "json"
        temperature_text = transcription_text(parts, "temperature")
        transcription_text(parts, "model")
        granularities = [
            part[2].decode("utf-8", errors="replace")
            for name in ("timestamp_granularities", "timestamp_granularities[]")
            for part in parts.get(name, [])
            if part[0] is None
        ]
    except (ValueError, UnicodeDecodeError) as exc:
        return error(400, "invalid_request", message=f"{exc}: a single text field")
    if language is not None and (
        len(language) != 2 or not language.isascii() or not language.islower()
    ):
        return error(
            400, "invalid_request", message="language: an ISO-639-1 code such as fr"
        )
    if response_format not in {"json", "text", "verbose_json"}:
        return error(
            400,
            "invalid_request",
            message="response_format: json, text or verbose_json (srt and vtt are "
            "not supported)",
        )
    temperature: float | None = None
    if temperature_text is not None:
        try:
            temperature = float(temperature_text)
        except ValueError:
            temperature = -1.0
        if not 0 <= temperature <= 1:
            return error(400, "invalid_request", message="temperature: 0 to 1")
    if "word" in granularities:
        return error(
            400,
            "invalid_request",
            message="timestamp_granularities: word is not supported, only segment",
        )
    if any(value != "segment" for value in granularities) or (
        granularities and response_format != "verbose_json"
    ):
        return error(
            400,
            "invalid_request",
            message="timestamp_granularities: segment, with response_format "
            "verbose_json",
        )
    if not privacy.allows("transcription"):
        return privacy_refusal(privacy.refusal("transcription"))
    if not gateway_transcription.configured():
        return error(503, "transcription_unavailable")
    store = ModelAccounting(request.state.key_store, request.state.api_key)
    developer = request.state.api_key.id
    try:
        request_id = store.reserve(
            developer, gateway_transcription.estimated_micro(len(audio))
        )
    except BudgetRefusal as exc:
        return budget_limit(exc)
    except KeyQuotaError as exc:
        return limit_reached(
            "quota_exceeded", key_limit_message(exc.values), **exc.values
        )
    except (PermissionError, ValueError):
        return error(429, "quota_exceeded")
    try:
        result = await gateway_transcription.transcribe(
            audio,
            filename=filename or "audio",
            content_type=file_type,
            language=language,
            temperature=temperature,
            segments=response_format == "verbose_json",
            timeout=300,
        )
    except gateway_transcription.ProviderLimit as exc:
        # D5: a provider quota or rate refusal is reported as such, never as an outage.
        store.finish(request_id, 0)
        return error(
            429,
            "provider_limit",
            message="the transcription provider refused for quota or rate limit",
            provider_status=exc.status,
        )
    except gateway_transcription.AudioRefused:
        store.finish(request_id, 0)
        return error(
            400, "invalid_request", message="file: the audio could not be decoded"
        )
    except gateway_transcription.ProviderUnavailable:
        store.finish(request_id, 0)
        return error(503, "transcription_unavailable")
    except (RuntimeError, ValueError, KeyError, aiohttp.ClientError):
        store.finish(request_id, 0)
        return error(502, "provider_error")
    # Without a measured duration the reservation is charged.
    store.finish(request_id, result["cost_micro"], 0, 0)
    logging.getLogger("atlas.api").info(
        json.dumps(
            {
                "event": "api_transcription",
                "key": developer,
                "bytes": len(audio),
                "seconds": result["duration"],
                "format": response_format,
            }
        )
    )
    if response_format == "text":
        return Response(result["text"], media_type="text/plain; charset=utf-8")
    if response_format == "verbose_json":
        return JSONResponse(
            {
                "task": "transcribe",
                "language": result["language"],
                "duration": result["duration"],
                "text": result["text"],
                "segments": result["segments"],
            }
        )
    payload: dict[str, object] = {"text": result["text"]}
    if result["language"] is not None:
        payload["language"] = result["language"]
    if result["duration"] is not None:
        payload["duration"] = result["duration"]
        payload["usage"] = {"type": "duration", "seconds": result["duration"]}
    return JSONResponse(payload)


@app.post("/audio/translations")
async def translations(request: Request) -> Response:
    missing = require(request, "model")
    if missing is not None:
        return missing
    return error(
        400,
        "translation_not_supported",
        message="audio translation to English is not supported; use "
        "/audio/transcriptions, then translate the text with a chat model",
    )


# Retrieval, deletion and cancellation need stored objects: nothing is stored.
@app.api_route("/responses/{response_id}", methods=["GET", "DELETE"])
async def stored_response(response_id: str) -> Response:
    return not_stored("response")


@app.api_route("/responses/{response_id}/{action}", methods=["GET", "POST"])
async def stored_response_action(response_id: str, action: str) -> Response:
    return not_stored("response")


@app.api_route("/conversations", methods=["GET", "POST"])
@app.api_route("/conversations/{path:path}", methods=["GET", "POST", "DELETE"])
async def stored_conversation(path: str = "") -> Response:
    return not_stored("conversation")


@app.get("/chat/completions")
@app.api_route("/chat/completions/{path:path}", methods=["GET", "POST", "DELETE"])
async def stored_completion(path: str = "") -> Response:
    return not_stored("chat.completion")


@app.post("/responses/input_tokens")
async def response_input_tokens(request: Request) -> Response:
    from packages.api_content import estimated_tokens
    from services.orchestrator.dev_input import responses as parse_responses

    missing = require(request, "model")
    if missing is not None:
        return missing
    try:
        raw = json.loads(await request.body())
        parsed = parse_responses(dict(raw, model="atlas-code", stream=False))
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return error(400, "invalid_request")
    inputs = parsed.model_dump(
        include={"messages", "tools"}, by_alias=True, exclude_none=True
    )
    return JSONResponse(
        {"object": "response.input_tokens", "input_tokens": estimated_tokens(inputs)}
    )


@app.post("/responses")
async def responses(request: Request) -> Response:
    from services.orchestrator.api_key_responses import respond

    return await respond(request)


def raw_model_ids() -> list[str]:
    from dev_gateway import raw_models

    return list(raw_models())


class ModelAccounting:
    """Layer member cost accounting over the raw model's existing reservation flow."""

    def __init__(self, store: Store, principal: Principal) -> None:
        self.store, self.principal = store, principal
        self.ledger = DailyLedger()
        self.reservations: dict[str, CostReservation] = {}

    def usage(self, developer: str) -> dict[str, object]:
        return self.store.usage(developer)

    def count_code_execution(self, request_id: str, limit: int) -> None:
        self.store.count_code_execution(request_id, limit)

    def reserve(self, developer: str, amount: int, *, monetary: bool = True) -> str:
        reservation = self.ledger.reserve_cost(
            self.principal.budget_user,
            Decimal(amount) / 1000000,
            "en",
            user_limits=not self.principal.budget_user.startswith("api-key:"),
        )
        try:
            identifier = self.store.reserve(developer, amount, monetary=monetary)
        except (KeyQuotaError, PermissionError, ValueError):
            self.ledger.settle_cost(reservation, Decimal(0))
            raise
        self.reservations[identifier] = reservation
        return identifier

    def finish(
        self,
        request_id: str,
        charged: int | None,
        incoming: int = 0,
        outgoing: int = 0,
        *,
        estimated: int = 0,
        measured: bool = True,
    ) -> None:
        self.store.finish(
            request_id,
            charged,
            incoming,
            outgoing,
            estimated=estimated,
            measured=measured,
        )
        reservation = self.reservations.pop(request_id)
        self.ledger.settle_cost(
            reservation,
            reservation.amount if charged is None else Decimal(charged) / 1000000,
        )


def principal(request: Request) -> Principal | None:
    value = getattr(request.state, "api_key", None)
    return value if isinstance(value, Principal) else None


install_messages(app)
