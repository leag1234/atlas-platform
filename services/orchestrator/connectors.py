"""Authenticated connector API client and per-request discovered tool groups."""

from __future__ import annotations

import logging
import asyncio
import hashlib
import json
import os
import time
from typing import Any
from uuid import UUID

import aiohttp
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from services.orchestrator.chat_schema import ChatRequest
from services.orchestrator.loop import Call, Message
from services.orchestrator.project_ui import (
    broker_identity,
    bounded_json,
    browser_origin,
    public_error,
    verified_subject,
)
from services.retrieval.project_identity import ProjectError

router = APIRouter()
BROWSER_OPERATIONS = frozenset(
    {
        "register",
        "member-register",
        "member-forget",
        "list",
        "member-rule",
        "project-list",
        "connect-token",
        "disconnect",
        "oauth-start",
        "oauth-finish",
        "discover",
        "call",
        "approve",
        "approval-status",
    }
)


def scoped(operation: str, data: dict[str, Any]) -> dict[str, Any]:
    """Discovery and calls reach the connectors' servers. In a strict turn only
    the member's own computers serve (docs/35-local-connector-agent.md, 3.6)."""
    from packages.privacy import allows

    if operation in {"discover", "call"} and not allows("connectors"):
        return dict(data, local_only=True)
    return data


# The chat's group of connector settings tools (Selection.offer_settings).
SETTINGS = "connector_settings"


def connector_call(name: str) -> bool:
    """A call the connector selection answers: a discovered tool (mcp_ for HTTPS
    connectors, mcplocal_ for those of the member's computer) or the switch."""
    return name.startswith(("mcp_", "mcplocal_")) or name == "switch_connector_group"


class Client:
    def __init__(
        self,
        subject: str,
        org: str,
        project: str | None = None,
        conversation: str | None = None,
    ) -> None:
        self.subject, self.org, self.project, self.conversation = (
            subject,
            org,
            project,
            conversation,
        )

    async def call(self, operation: str, data: dict[str, Any]) -> dict[str, Any]:
        from services.orchestrator.chat_pipeline import retrieval_url

        data = scoped(operation, data)

        async with aiohttp.ClientSession(
            trust_env=False, timeout=aiohttp.ClientTimeout(total=40)
        ) as client:
            identity = await broker_identity(
                client, self.subject, self.org, self.project
            )
            async with client.post(
                retrieval_url() + "/internal/atlas/connectors/" + operation,
                json=data,
                headers={"X-Atlas-Project-Identity": identity["identity"]},
                allow_redirects=False,
            ) as reply:
                result = await bounded_json(reply)
                if reply.status != 200:
                    raise ProjectError(
                        reply.status,
                        str(result.get("error", "connector_unavailable")),
                        str(result.get("message", "")),
                    )
                return result


@router.post("/api/mcp/{org}/{operation}")
@router.post("/api/atlas/mcp/{org}/{operation}")
async def public_api(org: UUID, operation: str, request: Request) -> Response:
    if (
        operation not in BROWSER_OPERATIONS
        or os.environ.get("ATLAS_MCP_CONNECTORS") != "1"
    ):
        return JSONResponse(dict(error="not_found"), status_code=404)
    try:
        browser_origin(request)
        async with aiohttp.ClientSession(
            trust_env=False, timeout=aiohttp.ClientTimeout(total=10)
        ) as client:
            subject = await verified_subject(request, client)
        body = bytearray()
        async with asyncio.timeout(5):
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > 16384:
                    raise ProjectError(
                        413,
                        "connector_request_limit",
                        f"Connector request: {len(body)} bytes; limit 16384 bytes",
                    )
        data = json.loads(body)
        project = data.pop("project_id", None)
        if project is not None:
            project = str(UUID(project))
        result = await Client(subject, str(org), project).call(operation, data)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except ProjectError as exc:
        return public_error(exc)
    except (ValueError, TypeError, AttributeError, aiohttp.ClientError, TimeoutError):
        return JSONResponse(
            dict(error="connector_unavailable_or_refused"), status_code=400
        )


@router.get("/api/mcp/{org}/oauth/callback/{connector}")
@router.get("/api/atlas/mcp/{org}/oauth/callback/{connector}")
async def oauth_callback(org: UUID, connector: UUID, request: Request) -> Response:
    if os.environ.get("ATLAS_MCP_CONNECTORS") != "1":
        return JSONResponse(dict(error="not_found"), status_code=404)
    query = dict(request.query_params)
    # Access loggers inspect the ASGI scope on completion; codes must not be logged.
    request.scope["query_string"] = b""
    try:
        async with aiohttp.ClientSession(
            trust_env=False, timeout=aiohttp.ClientTimeout(total=10)
        ) as client:
            subject = await verified_subject(request, client)
        result = await Client(subject, str(org)).call(
            "oauth-finish",
            dict(
                connector_id=str(connector),
                state=query.get("state", ""),
                code=query.get("code", ""),
            ),
        )
        return JSONResponse(
            result,
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )
    except ProjectError as exc:
        return public_error(exc)
    except (ValueError, aiohttp.ClientError, TimeoutError):
        return JSONResponse(dict(error="oauth_callback_refused"), status_code=400)


async def authenticate(request: Request, payload: ChatRequest) -> None:
    if payload._api_key_request:
        return
    if os.environ.get("ATLAS_MCP_CONNECTORS") != "1":
        return
    # Browser calls keep the strict origin check; the chat interface backend
    # calls server to server, without fetch metadata, like the chat endpoint.
    browser = (
        request.headers.get("origin") is not None
        or request.headers.get("sec-fetch-site") is not None
    )
    if browser:
        browser_origin(request)
    async with aiohttp.ClientSession(
        trust_env=False, timeout=aiohttp.ClientTimeout(total=10)
    ) as client:
        if payload._project_subject:
            subject = payload._project_subject
        elif browser:
            subject = await verified_subject(request, client)
        else:
            # The verified email the interface forwards, as for chat Work.
            subject = request.headers.get("x-openwebui-user-email", "").strip()
            if "@" not in subject:
                return
        if (
            payload.org_id
            and payload.connector_org_id
            and payload.org_id != payload.connector_org_id
        ):
            raise ProjectError(409, "connector_scope_conflict")
        org = payload.org_id or payload.connector_org_id
        if org is not None:
            org = str(UUID(org))
        if org is None:
            try:
                memberships = (await broker_identity(client, subject, None, None))[
                    "memberships"
                ]
            except ProjectError:
                # Not a member (a service identity, a health check): the turn
                # goes on without connectors instead of failing.
                return
            if len(memberships) != 1:
                # Ordinary chat cannot guess an organization for multi-org members.
                return
            org = str(memberships[0]["org_id"])
        payload._connector_scope = dict(
            subject=subject,
            org=org,
            project=payload.project_id,
            conversation=payload.conversation_id,
        )


class Selection:
    def __init__(self, client: Client, groups: list[dict[str, Any]]) -> None:
        self.client = client
        self.groups: dict[str, tuple[str, ...]] = {}
        self.catalog: dict[str, Any] = {}
        self.targets: dict[str, tuple[str, str]] = {}
        self.labels: dict[str, Any] = {}
        self.waiting: dict[str, list[str]] = {}
        self.active = "chat"
        self.base: list[dict[str, Any]] = []
        self.model: Any = None
        self.approvals: list[dict[str, Any]] = []
        # The Work turn's monotonic deadline: an approval wait never outlives the turn.
        self.turn_deadline: float | None = None
        for group in groups:
            key = "connector_" + group["id"].replace("-", "")
            self.labels[key] = dict(name=group["name"], tools={})
            names = []
            # A connector of the member's own computer is owned infrastructure
            # for the privacy levels (packages/privacy.py, tool_capability).
            prefix = "mcplocal_" if group.get("transport") == "agent" else "mcp_"
            for tool in group["tools"]:
                name = (
                    prefix
                    + hashlib.sha256(
                        (group["id"] + ":" + tool["name"]).encode()
                    ).hexdigest()[:24]
                )
                self.targets[name] = (group["id"], tool["name"])
                self.catalog[name] = dict(
                    type="function",
                    function=dict(
                        name=name,
                        description=group["name"]
                        + ": "
                        + tool["name"]
                        + ". "
                        + tool["description"],
                        parameters=tool["inputSchema"],
                    ),
                )
                self.labels[key]["tools"][name] = tool["name"]
                names.append(name)
            self.groups[key] = tuple(names)
            if group.get("transport") == "agent":
                # A connector of the member's computer: its state, and the tools it
                # offers that the member has not allowed yet (docs/35, policy).
                waiting = [
                    str(tool["name"])
                    for tool in group.get("offered", [])
                    if str(tool.get("name")) not in self.labels[key]["tools"].values()
                ]
                self.labels[key]["state"] = group.get("state")
                if waiting:
                    self.labels[key]["not_allowed"] = len(waiting)
                    self.waiting[key] = waiting[:64]

    def bind(self, model: Any) -> None:
        from services.orchestrator.api_key_edge import key_call

        if key_call.get():
            return
        self.model = model
        self.base = [
            tool for tool in model.tools if tool["function"]["name"] != "mcp_call"
        ]
        self.refresh()

    def offer_settings(self) -> None:
        """A group with the connector settings tools, for a chat turn: whatever
        route the request took, the user's word on what a connector may do is
        recorded, never only promised (staging 2026-12-07)."""
        from services.orchestrator import connector_tools

        if not connector_tools.enabled() or not self.labels:
            return
        names = ("connector_list", "connector_change")
        for declaration in connector_tools.declarations():
            function = declaration["function"]
            if isinstance(function, dict) and function.get("name") in names:
                self.catalog[str(function["name"])] = declaration
        self.groups[SETTINGS] = names
        self.labels[SETTINGS] = dict(
            name="Connector settings: list the user's connectors, record which "
            "tools each may use and which ask the user first",
            tools={},
        )
        if self.model is not None:
            self.refresh()

    def refresh(self, focus: str | None = None) -> None:
        switch = dict(
            type="function",
            function=dict(
                name="switch_connector_group",
                description="Select chat tools or a connector for the next step. Chat tools: "
                + json.dumps([tool["function"]["name"] for tool in self.base])
                + ". Groups: "
                + json.dumps(self.labels)
                + ". Optional focus selects a discovered tool within the group. Approval must come from the user interface."
                + (
                    " What a connector may do (which tools are allowed, which ask the "
                    "user first) changes only through connector_change, always "
                    "offered here: when the user asks for such a change, call it "
                    "before answering; a setting is never changed by saying so."
                    if SETTINGS in self.groups
                    else ""
                ),
                parameters=dict(
                    type="object",
                    properties=dict(
                        group=dict(type="string", enum=["chat", *self.groups]),
                        focus=dict(type="string"),
                    ),
                    required=["group"],
                    additionalProperties=False,
                ),
            ),
        )
        selected = self.base
        if self.active == "chat" and focus:
            selected = sorted(
                selected, key=lambda tool: tool["function"]["name"] != focus
            )
        if self.active != "chat":
            names = self.groups[self.active]
            if focus in names:
                names = (str(focus), *(name for name in names if name != focus))
            selected = [self.catalog[name] for name in names]
        # The settings tools stay in view beside any group: a change of what a
        # connector may do is then one call away, never behind a switch.
        settings = [self.catalog[name] for name in self.groups.get(SETTINGS, ())]
        shown = {tool["function"]["name"] for tool in settings}
        selected = [tool for tool in selected if tool["function"]["name"] not in shown]
        self.model.tools = [switch, *settings, *selected[:7]]

    async def execute(self, call: Call, timeout: float) -> Message:
        from services.orchestrator.api_key_edge import key_call

        if key_call.get():
            return {"error": "insufficient_scope", "missing_scope": "connectors"}
        if call.name == "switch_connector_group":
            try:
                data = json.loads(call.arguments)
            except ValueError:
                return dict(error="invalid_connector_group")
            if not isinstance(data, dict) or not isinstance(data.get("group"), str):
                return dict(error="invalid_connector_group")
            group = data.get("group")
            if set(data) - {"group", "focus"} or group not in {"chat", *self.groups}:
                return dict(error="invalid_connector_group")
            if data.get("focus") is not None and data["focus"] not in (
                tuple(tool["function"]["name"] for tool in self.base)
                if group == "chat"
                else self.groups.get(group, ())
            ):
                return dict(error="invalid_connector_focus")
            self.active = group
            self.refresh(data.get("focus"))
            result: dict[str, Any] = dict(
                group=group, tools=[t["function"]["name"] for t in self.model.tools]
            )
            label = self.labels.get(group, {})
            if label.get("state") not in {None, "connected"}:
                result["state"] = label["state"]
            if self.waiting.get(group):
                result["not_allowed"] = self.waiting[group]
                result["next_step"] = (
                    "These tools of the connector are not allowed yet: only tools the "
                    "server marks read-only are allowed until the user chooses. Tell "
                    "the user what the connector offers, grouped by what the tools do, "
                    "and ask which ones Atlas may use; their answer is recorded with "
                    "connector_change."
                )
            return result
        if call.name not in self.targets:
            return dict(error="connector_tool_not_selected")
        if self.model is not None and call.name not in {
            t["function"]["name"] for t in self.model.tools
        }:
            return dict(error="connector_tool_not_selected")
        connector, tool = self.targets[call.name]
        try:
            result = await self.client.call(
                "call",
                dict(
                    connector_id=connector,
                    tool=tool,
                    arguments=json.loads(call.arguments),
                    conversation_id=self.client.conversation,
                ),
            )
            if result.get("state") != "approval_required":
                return result
            self.approvals.append(result)
            from services.orchestrator.stream_client import sink_context

            sink = sink_context.get()
            if sink is not None:
                await sink(
                    dict(
                        phase="connector_approval",
                        approval=result,
                        org_id=self.client.org,
                    )
                )
                await sink(dict(work_step=dict(phase="waiting_for_approval")))
            wait = min(
                float(os.environ.get("ATLAS_CONNECTOR_APPROVAL_WAIT_S", "120")),
                timeout,
            )
            turn_deadline = self.turn_deadline
            if turn_deadline is not None:
                wait = min(wait, max(0.0, turn_deadline - time.monotonic()))
            loop = asyncio.get_running_loop()
            deadline = loop.time() + wait
            while True:
                if loop.time() >= deadline:
                    return dict(state="approval_timeout")
                await asyncio.sleep(min(1, deadline - loop.time()))
                try:
                    status = await self.client.call(
                        "approval-status",
                        dict(
                            approval_id=result["approval_id"],
                            conversation_id=result.get("conversation_id"),
                        ),
                    )
                except ProjectError as exc:
                    if exc.body["error"] == "connector_approval_expired":
                        return dict(state="approval_timeout")
                    raise
                if status.get("state") != "pending":
                    return status
        except ProjectError as exc:
            return dict(error=exc.body["error"], message=exc.body["message"])


# A discovery that failed at once is asked again; one that took longer is not:
# the person waits for an answer.
DISCOVER_AGAIN_SECONDS = 5.0
UNLISTED = (
    "The user's connectors could not be listed for this answer, so none can be "
    "used. Answer what does not need one. When the request needs a connector, say "
    "that it could not be reached this time and that the user can ask again."
)


async def discovered(client: Client) -> dict[str, Any] | None:
    """The member's connectors, or None when they cannot be listed.

    Connectors serve some requests; the answer never depends on them being
    listed. A refusal here stopped the whole answer of a question about an
    attached document, seconds after a restart (production 2026-12-29).
    """
    for attempt in range(2):
        began = time.monotonic()
        try:
            return await client.call("discover", {})
        except Exception as error:  # noqa: BLE001 - said, never fatal
            seconds = time.monotonic() - began
            again = attempt == 0 and seconds < DISCOVER_AGAIN_SECONDS
            logging.getLogger(__name__).warning(
                json.dumps(
                    {
                        "event": "connectors_not_listed",
                        "error": type(error).__name__,
                        "seconds": round(seconds, 1),
                        "again": again,
                    }
                )
            )
            if not again:
                return None
            await asyncio.sleep(1)
    return None


def unlisted(client: Client) -> Selection:
    """A selection without any tool that tells the model why it is empty."""
    selection = Selection(client, [])
    selection.labels["unavailable"] = dict(name=UNLISTED, tools={})
    return selection


async def prepare(request: ChatRequest) -> Selection | None:
    # Connectors reach third-party servers: in a strict privacy turn only the
    # member's own computers serve (Client.call asks for them alone).
    if request._api_key_request:
        return None
    if not request._connector_scope:
        return None
    scope = request._connector_scope
    client = Client(
        str(scope["subject"]),
        str(scope["org"]),
        scope.get("project"),
        scope.get("conversation"),
    )
    result = await discovered(client)
    if result is None:
        return unlisted(client)
    # The member's connectors whose tools declare nothing: which only read
    # (owner decision 2026-12-21, reads run without asking), judged once.
    from services.orchestrator.connector_effects import settle

    await settle(client, result["connectors"])
    selection = Selection(client, result["connectors"])
    selection.approvals = request._connector_approvals
    return selection
