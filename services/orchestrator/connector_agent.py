"""The member's computer serving MCP connectors: its script, gateway and two calls.

docs/35-local-connector-agent.md. The member pastes one line on his computer
(connector.sh, readable at /api/atlas/connect/connector.sh). The script picks, on that
computer, the program that serves the connector, downloads the readable
gateway (/api/atlas/connect/connector/gateway.py), presents a one-time token once
(enrolment) and announces each session it starts, signed with its host key.

As for connected computers (machine_connect.py), both calls come from a
terminal with no browser session: the tokens are bound to one member, one
organization and one agent by an HMAC under the instance's identity secret,
and the connector broker decides everything else as that member.
"""

from __future__ import annotations

import os
from pathlib import Path
import shlex
import time
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse

from services.orchestrator.machine_connect import (
    TOKEN_S,
    UPTERM_DOWNLOAD,
    UPTERM_VERSION,
    _body,
    _refused,
    known_host,
    origin,
    seal,
    unseal,
)

router = APIRouter()
RUNNER = Path(__file__).resolve().parents[1] / "runner"
SCRIPT = RUNNER / "connector.sh"
GATEWAY = RUNNER / "connector_gateway.py"


def enabled() -> bool:
    from services.runner.relay import enabled as relay

    return relay() and os.environ.get("ATLAS_MCP_CONNECTORS") == "1"


def enrolment_token(subject: str, org: str, agent: str, nonce: str) -> str:
    return seal(
        k="agent-enrol",
        s=subject,
        o=org,
        m=agent,
        n=nonce,
        e=int(time.time()) + TOKEN_S,
    )


def connect_command(token: str, name: str) -> str:
    """The one line the member pastes on the computer that runs the server."""
    base = origin()
    return (
        "mkdir -p ~/.atlas && curl -fsSL "
        + base
        + "/api/atlas/connect/connector.sh -o ~/.atlas/connector.sh && sh ~/.atlas/connector.sh "
        + base
        + " "
        + token
        + " "
        + shlex.quote(name)
    )


async def _as_member(
    claims: dict[str, Any], operation: str, data: dict[str, Any]
) -> dict[str, Any]:
    from services.orchestrator.connectors import Client

    return await Client(str(claims["s"]), str(claims["o"])).call(
        operation, dict(data, agent_id=str(claims["m"]))
    )


@router.get("/api/atlas/connect/connector.sh")
async def script() -> Response:
    if not enabled():
        return _refused("not_found", 404)
    return PlainTextResponse(
        SCRIPT.read_text(),
        media_type="text/x-shellscript",
        headers={"Cache-Control": "no-cache"},
    )


@router.get("/api/atlas/connect/connector/gateway.py")
async def gateway() -> Response:
    if not enabled():
        return _refused("not_found", 404)
    return PlainTextResponse(
        GATEWAY.read_text(),
        media_type="text/x-python",
        headers={"Cache-Control": "no-cache"},
    )


@router.post("/api/atlas/connect/connector/enrol")
async def enrol(request: Request) -> Response:
    if not enabled():
        return _refused("not_found", 404)
    from services.retrieval.project_identity import ProjectError
    from services.runner.relay import relay_key

    try:
        data = await _body(request)
        claims = unseal(str(data.pop("token", "")), "agent-enrol")
        body = await _as_member(
            claims,
            "agent-enrol",
            dict(
                nonce=claims["n"],
                host_key=str(data["host_key"]),
                os=str(data["os"]),
                arch=str(data["arch"]),
            ),
        )
        relay_url = os.environ["ATLAS_RELAY_PUBLIC_URL"]
        return JSONResponse(
            dict(
                agent=seal(k="agent", s=claims["s"], o=claims["o"], m=claims["m"]),
                agent_id=str(claims["m"]),
                guest_key=body["guest_key"],
                relay_url=relay_url,
                relay_known_host=known_host(relay_url, relay_key()),
                upterm_version=UPTERM_VERSION,
                upterm_download=os.environ.get("ATLAS_RELAY_DOWNLOAD", UPTERM_DOWNLOAD),
            ),
            headers={"Cache-Control": "no-store"},
        )
    except ProjectError as exc:
        return _refused(str(exc.body.get("error", "connect_refused")), exc.status)
    except (ValueError, KeyError, TypeError) as exc:
        return _refused(
            str(exc) if str(exc).startswith("connect_") else "invalid_request"
        )


@router.post("/api/atlas/connect/connector/announce")
async def announce(request: Request) -> Response:
    if not enabled():
        return _refused("not_found", 404)
    from services.retrieval.project_identity import ProjectError

    try:
        data = await _body(request)
        claims = unseal(str(data.pop("agent", "")), "agent")
        body = await _as_member(
            claims,
            "agent-announce",
            dict(message=str(data["message"]), signature=str(data["signature"])),
        )
        return JSONResponse(body, headers={"Cache-Control": "no-store"})
    except ProjectError as exc:
        return _refused(str(exc.body.get("error", "announce_refused")), exc.status)
    except (ValueError, KeyError, TypeError):
        return _refused("invalid_request")
