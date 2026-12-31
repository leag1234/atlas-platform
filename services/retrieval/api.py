"""Retrieval-owned HTTP boundary for M7; no cross-service database access."""

import os
from packages.ports import atlas_ports

from fastapi import FastAPI, HTTPException
from psycopg import Error as DatabaseError

from services.retrieval.search import Gateway, rank_scored
from services.retrieval.store import Chunk, Store
from services.retrieval.tool import Request

from services.retrieval.project_api import router
from services.retrieval.connector_api import router as connector_router
from services.retrieval.user_memory_api import router as memory_router
from services.retrieval.project_schedule_api import router as schedule_router
from services.retrieval.project_supervision_api import router as supervision_router

app = FastAPI(title="ATLAS retrieval")
app.include_router(router)
app.include_router(memory_router)

app.include_router(connector_router)


def store() -> Store:
    return Store(os.environ["ATLAS_RETRIEVAL_DSN"])


def public(chunk: Chunk) -> dict[str, object]:
    return chunk.model_dump(include={"chunk_id", "doc_id", "source", "text"})


@app.post("/search")
def search(request: Request) -> dict[str, object]:
    try:
        ranked = rank_scored(
            request.query,
            store().read(),
            Gateway(os.environ.get("ATLAS_GATEWAY_URL", atlas_ports().url("gateway"))),
        )
        return {
            "passages": [{**public(chunk), "score": score} for chunk, score in ranked]
        }
    except (ValueError, RuntimeError, OSError, DatabaseError):
        raise HTTPException(503, "retrieval_unavailable") from None


@app.get("/sources/{chunk_id}")
def source(chunk_id: str) -> dict[str, object]:
    if len(chunk_id) != 64 or any(c not in "0123456789abcdef" for c in chunk_id):
        raise HTTPException(400, "invalid_chunk_id")
    try:
        return public(store().resolve(chunk_id))
    except KeyError:
        raise HTTPException(404, "chunk_not_found") from None
    except (OSError, DatabaseError):
        raise HTTPException(503, "retrieval_unavailable") from None


app.include_router(schedule_router)
app.include_router(supervision_router)
