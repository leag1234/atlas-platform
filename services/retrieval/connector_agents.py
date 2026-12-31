"""Member computers that serve MCP connectors through the Atlas relay.

docs/35-local-connector-agent.md. An agent is one computer of one member: its
own Atlas key (kept by the runner broker), its enrolled upterm host key, and
the session it announced. Atlas reaches it like a connected computer
(services/runner/relay.py), but every request lands on the connector gateway
the computer forced (services/runner/connector_gateway.py), never a shell.

Agent records live in the connector broker store, category `agent`, owned by
the member. The tool list of each agent connector is kept in category `tools`
with its pinned digest, so conversations do not reach the computer to list
tools.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import secrets
from typing import Any, TYPE_CHECKING
from uuid import UUID, uuid4

from services.retrieval.project_identity import ProjectError
from services.runner.connector_gateway import server_notes, tools_digest

if TYPE_CHECKING:
    from services.retrieval.connector_service import Service

Json = dict[str, Any]
ENROL_S = 900
AGENTS = 4
CONNECTORS = 8
OFFLINE = {"machine_not_connected", "credential_unavailable", "relay_unavailable"}


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class Agents:
    def __init__(self, service: Service) -> None:
        self.service = service
        self.store, self.org, self.member = service.store, service.org, service.member

    # ---- records

    def all(self) -> list[Json]:
        return self.store.list(self.org, "agent", self.member)

    def get(self, identifier: str) -> Json:
        value = self.store.get(self.org, "agent", self.member, str(UUID(identifier)))
        if value is None:
            raise ProjectError(404, "not_found")
        return value

    def save(self, agent: Json) -> None:
        self.store.put(self.org, "agent", self.member, agent["id"], agent)

    def connectors(self, agent_id: str) -> list[Json]:
        return [
            value
            for value in self.store.list(self.org, "connector", self.member)
            if value.get("agent_id") == agent_id
        ]

    def target(self, agent: Json) -> Json:
        """The runner's view of this computer: a relayed target that only serves MCP."""
        return dict(
            id=agent["id"],
            transport="relay",
            role="connector",
            owner_member_id=self.member,
            credential_ref=agent["credential_ref"],
            credential_fingerprint=agent["credential_fingerprint"],
            relay_host_key=agent.get("relay_host_key"),
            relay_user=agent.get("relay_user"),
        )

    def permit(self, agent: Json | None = None) -> Json:
        auth: Json = dict(org_id=self.org, personal=True, member_id=self.member)
        if agent is not None:
            auth["target"] = self.target(agent)
        return auth

    async def runner(self, operation: str, agent: Json | None, **data: Any) -> Json:
        from services.runner.channel import call

        return await asyncio.to_thread(call, operation, self.permit(agent), **data)

    # ---- pairing

    async def request(self, computer: str) -> tuple[Json, str]:
        """The member's agent named `computer` (made if new) and a one-time nonce."""
        nonce = secrets.token_urlsafe(32)
        enrol = dict(
            digest=hashlib.sha256(nonce.encode()).hexdigest(),
            expires_at=(datetime.now(timezone.utc) + timedelta(seconds=ENROL_S))
            .isoformat()
            .replace("+00:00", "Z"),
        )
        agent = next((item for item in self.all() if item["name"] == computer), None)
        if agent is None:
            if len(self.all()) >= AGENTS:
                raise ProjectError(409, "connector_agent_limit")
            generated = await self.runner("generate", None)
            agent = dict(
                id=str(uuid4()),
                name=computer,
                credential_ref=str(UUID(generated["credential_ref"])),
                credential_fingerprint=str(generated["fingerprint"]),
                public_key=str(generated["public_key"]),
                relay_host_key=None,
                relay_user=None,
                relay_announced_at=0,
                connected_at=None,
                os=None,
                arch=None,
                created_at=now(),
            )
        agent["enrol"] = enrol
        self.save(agent)
        self.service.scope.event("connector_agent_pairing_requested")
        return agent, nonce

    async def enrol(self, data: Json) -> Json:
        """The computer presents the one-time nonce and its host key, once."""
        from services.runner.relay import host_key

        if set(data) != {"agent_id", "nonce", "host_key", "os", "arch"}:
            raise ValueError("connector_operation_invalid")
        agent = self.get(str(data["agent_id"]))
        enrol = agent.get("enrol") or {}
        if (
            not enrol.get("digest")
            or datetime.fromisoformat(enrol["expires_at"]) <= datetime.now(timezone.utc)
            or not hmac.compare_digest(
                enrol["digest"],
                hashlib.sha256(str(data["nonce"]).encode()).hexdigest(),
            )
        ):
            raise ProjectError(410, "connect_token_expired_or_used")
        if (
            data["os"] not in {"macos", "linux"}
            or not str(data["arch"]).replace("_", "").isalnum()
        ):
            raise ValueError("connector_operation_invalid")
        key = host_key(str(data["host_key"]))
        agent["enrol"] = None
        self.save(agent)
        candidate = dict(agent, relay_host_key=key)
        admitted = await self.runner("relay-admit", candidate, host_key=key)
        agent.update(
            relay_host_key=key,
            relay_user=None,
            os=data["os"],
            arch=str(data["arch"])[:40],
        )
        self.save(agent)
        self.service.scope.event("connector_agent_enrolled")
        return dict(
            guest_key=agent["public_key"],
            relay_host_key=str(admitted.get("relay_host_key", "")),
        )

    async def announce(self, data: Json) -> Json:
        """The computer's signed word that its session started or ended."""
        if set(data) != {"agent_id", "message", "signature"}:
            raise ValueError("connector_operation_invalid")
        agent = self.get(str(data["agent_id"]))
        if not agent.get("relay_host_key"):
            raise ProjectError(404, "not_found")
        found = await self.runner(
            "relay-verify",
            agent,
            message=str(data["message"]),
            signature=str(data["signature"]),
        )
        if found.get("target_id") != agent["id"]:
            raise ProjectError(409, "invalid_announcement")
        if int(found["at"]) <= int(agent.get("relay_announced_at") or 0):
            raise ProjectError(409, "announcement_replayed")
        agent.update(relay_user=found["user"], relay_announced_at=int(found["at"]))
        if found["user"] is None:
            self.save(agent)
            self.service.scope.event("connector_agent_disconnected")
            return dict(connected=False)
        agent["connected_at"] = now()
        self.save(agent)
        self.service.scope.event("connector_agent_connected")
        states = []
        for connector in self.connectors(agent["id"]):
            states.append(
                dict(name=connector["name"], state=await self.refresh(connector, agent))
            )
        return dict(connected=True, connectors=states)

    # ---- tools

    def tools(self, connector_id: str) -> Json:
        return self.store.get(self.org, "tools", self.member, connector_id) or {}

    async def exchange(
        self, agent: Json, connector: Json, method: str, params: Json, **extra: Any
    ) -> Json:
        """One request through the relay to the gateway of the member's computer."""
        if not agent.get("relay_user"):
            raise ProjectError(409, "computer_offline")
        request = dict(v=1, connector=connector["name"], method=method, params=params)
        request.update(extra)
        try:
            answer = await self.runner("mcp", agent, request=request)
        except ProjectError as exc:
            if exc.body.get("error") in OFFLINE:
                raise ProjectError(409, "computer_offline") from None
            raise
        if "error" in answer:
            error = answer["error"] if isinstance(answer["error"], dict) else {}
            code = str(error.get("code", "connector_unavailable"))
            raise ProjectError(
                409 if code == "connector_tools_changed" else 422,
                code,
                ", ".join(
                    f"{key}={error[key]}"
                    for key in ("tool", "argument", "rule")
                    if key in error
                ),
            )
        result = answer.get("result")
        if not isinstance(result, dict):
            raise ProjectError(502, "connector_unavailable")
        return result

    async def refresh(self, connector: Json, agent: Json | None = None) -> str:
        """List the connector's tools on the computer; pin them the first time."""
        agent = agent or self.get(connector["agent_id"])
        try:
            listed = await self.exchange(agent, connector, "tools/list", {})
        except ProjectError as exc:
            return str(exc.body.get("error", "connector_unavailable"))
        tools = await asyncio.to_thread(
            self.service.validated_tools, listed.get("tools")
        )
        digest = tools_digest(tools)
        # Absent from a computer paired before the gateway sent it.
        notes = server_notes(listed.get("instructions"))
        saved = self.tools(connector["id"])
        if not saved.get("digest") or saved["digest"] == digest:
            saved = dict(
                tools=tools,
                digest=digest,
                instructions=notes,
                pending=None,
                checked_at=now(),
            )
            state = "connected"
        else:
            # A different list waits for the member's word before any call.
            saved = dict(
                saved,
                pending=dict(tools=tools, digest=digest, instructions=notes),
            )
            state = "tools_changed"
        self.store.put(self.org, "tools", self.member, connector["id"], saved)
        return state

    def state(self, connector: Json) -> str:
        agent = self.store.get(self.org, "agent", self.member, connector["agent_id"])
        saved = self.tools(connector["id"])
        if agent is None or not agent.get("relay_host_key"):
            return "awaiting_computer"
        if saved.get("pending"):
            return "tools_changed"
        if not agent.get("relay_user"):
            return "computer_offline"
        if not saved.get("digest"):
            return "awaiting_computer"
        return "connected"

    def accept(self, connector: Json) -> None:
        saved = self.tools(connector["id"])
        pending = saved.get("pending")
        if not pending:
            return
        self.store.put(
            self.org,
            "tools",
            self.member,
            connector["id"],
            dict(
                tools=pending["tools"],
                digest=pending["digest"],
                instructions=pending.get("instructions", ""),
                pending=None,
            ),
        )

    async def forget(self, connector: Json) -> None:
        """Forgetting the last connector of a computer also forgets the computer."""
        self.store.delete(self.org, self.member, connector["id"])
        agent = self.store.get(self.org, "agent", self.member, connector["agent_id"])
        if agent is None or self.connectors(agent["id"]):
            return
        try:
            await self.runner("forget", agent)
        finally:
            with self.store.connect() as db:
                db.execute(
                    "DELETE FROM entries WHERE org=? AND category='agent' AND owner=? AND id=?",
                    (self.org, self.member, agent["id"]),
                )
            self.service.scope.event("connector_agent_forgotten")


def limit_reached(agents: Agents, agent_id: str) -> bool:
    return len(agents.connectors(agent_id)) >= CONNECTORS
