"""REQ-KEY-03/04: public Responses using the shared raw inference adapter."""

import asyncio
import json

from fastapi import Request
from fastapi.responses import Response

from services.orchestrator.api_key_edge import (
    ModelAccounting,
    budget_limit,
    error,
    require,
)
from services.orchestrator.daily_budget import BudgetRefusal
from services.orchestrator.dev_inference import chat
from services.orchestrator.dev_input import SemanticFieldError, StorageRefusal
from api_routing import select_public_model

# The most this API accepts. Codex sends no max_output_tokens and treats a cut answer as
# a failure it asks again for, identically: four answers stopped at 16384 tokens ended one
# client run with nothing done (2026-12-17). OpenAI applies no lower default.
KEY_DEFAULT_OUTPUT_TOKENS = 32768


async def respond(request: Request) -> Response:
    try:
        body = bytearray()
        async with asyncio.timeout(60):
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > 8388608:
                    return error(413, "body_limit", measured=len(body), limit=8388608)
        raw = json.loads(body)
        if not isinstance(raw, dict) or not isinstance(raw.get("model"), str):
            return error(400, "invalid_request")
    except (ValueError, TimeoutError, RecursionError):
        return error(400, "invalid_request")
    from packages.api_content import assistant_name

    # The model name chooses the usage, and so the scope it needs.
    missing = require(request, "assistant" if assistant_name(raw["model"]) else "model")
    if missing is not None:
        return missing
    from services.orchestrator.api_key_edge import body_privacy

    if (refused := body_privacy(request, raw)) is not None:
        return refused
    from services.orchestrator.api_limits import refusal

    # Hard content limits answer before any model, whatever the model name.
    if (limited := refusal(raw, "responses", raw["model"])) is not None:
        return limited

    if assistant_name(raw["model"]):
        from services.orchestrator import assistant_bridge

        try:
            return await assistant_bridge.serve(request, raw, "responses")
        except PermissionError as exc:
            return error(400, "assistant_runs_its_own_tools", message=str(exc))
        except StorageRefusal as exc:
            return error(400, "storage_not_supported", message=str(exc))
        except SemanticFieldError as exc:
            # Named refusals (field, hosted tool, stored prompt) reach the client as written.
            return error(400, "invalid_request", message=str(exc))
        except (ValueError, KeyError, TypeError):
            return error(400, "invalid_request")
    try:
        public_model = select_public_model(raw["model"])
    except ValueError:
        return error(400, "invalid_model")
    selected = "raw/public-routing"
    raw["model"] = selected
    # Codex sends no max_output_tokens; one long tool call (a whole file) can exceed
    # 4096 tokens and end the turn as incomplete (reported 2026-10-31).
    raw.setdefault("max_output_tokens", KEY_DEFAULT_OUTPUT_TOKENS)
    request._body = json.dumps(raw).encode()
    request.state.store = ModelAccounting(
        request.state.key_store, request.state.api_key
    )
    request.state.developer = request.state.api_key.id
    try:
        return await chat(
            request,
            "responses",
            raw_model=selected,
            public_model=public_model,
        )
    except BudgetRefusal as exc:
        return budget_limit(exc)
