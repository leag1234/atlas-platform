"""Private supervisor transport, for the orchestrator's minute loop only."""

import asyncio
import os
import time
from typing import Any

import psycopg
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from services.retrieval import project_supervision
from services.retrieval.project_identity import (
    Identity,
    ProjectError,
    authenticate_broker,
    verify,
)
from services.retrieval.project_scoped_api import store
from services.retrieval.project_lead import Reviewed
from services.retrieval.project_supervision import Judged, Launched, Supervision, Tick

router = APIRouter()
# A review sends eight points of a few sentences each.
MAX_BYTES = 65536


def run(operation: str, identity: Identity | None, raw: bytes) -> dict[str, Any]:
    repository = store(os.environ.get("ATLAS_PROJECT_DSN", ""))
    if operation == "tick":
        asked = Tick.model_validate_json(raw or b"{}")
        return dict(
            jobs=project_supervision.tick(
                repository, int(time.time()) + 60, asked.started
            )
        )
    if identity is None:
        raise ProjectError(401, "unauthenticated")
    if operation == "judged":
        return project_supervision.judged(
            repository, identity, Judged.model_validate_json(raw)
        )
    if operation == "reviewed":
        return project_supervision.reviewed(
            repository, identity, Reviewed.model_validate_json(raw)
        )
    if operation == "failed":
        with repository.scope(identity, identity.org) as scope:
            Supervision(scope).failed(Launched.model_validate_json(raw))
        return {}
    raise ProjectError(404, "not_found")


@router.post("/internal/atlas/supervisor/{operation}")
async def supervisor(request: Request, operation: str) -> Response:
    headers = {"Cache-Control": "private, no-store"}
    try:
        if not project_supervision.enabled():
            raise ProjectError(409, "feature_not_available")
        authenticate_broker(
            request.headers.get("x-atlas-execution-secret", ""),
            os.environ.get("ATLAS_PROJECT_EXECUTION_SECRET", ""),
        )
        if (
            request.headers.get("x-atlas-execution-audience")
            != "atlas-retrieval-execution"
        ):
            raise ProjectError(401, "unauthenticated")
        if "origin" in request.headers or any(
            name.startswith("sec-fetch-") for name in request.headers
        ):
            raise ProjectError(403, "origin_rejected")
        raw = bytearray()
        async with asyncio.timeout(5):
            async for chunk in request.stream():
                raw.extend(chunk)
                if len(raw) > MAX_BYTES:
                    raise ProjectError(413, "size_limit")
        identity = (
            None
            if operation == "tick"
            else verify(
                request.headers.get("x-atlas-project-identity", ""),
                os.environ.get("ATLAS_PROJECT_SIGNING_KEY", "").encode(),
            )
        )
        result = await asyncio.to_thread(run, operation, identity, bytes(raw))
        return JSONResponse(result, headers=headers)
    except ProjectError as exc:
        return JSONResponse(exc.body, status_code=exc.status, headers=headers)
    except ValueError:
        return JSONResponse(
            ProjectError(422, "invalid_request").body, status_code=422, headers=headers
        )
    except (psycopg.Error, OSError, TimeoutError):
        return JSONResponse(
            ProjectError(503, "dependency_unavailable").body,
            status_code=503,
            headers=headers,
        )
