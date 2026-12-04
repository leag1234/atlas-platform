"""Conversation setup for a member's own MCP connectors.

The member declares a connector in the chat, exactly as for one of his own
machines. Credentials stay in the broker and are never returned here.
"""

from __future__ import annotations

import os
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

Json = dict[str, Any]
Auth = Literal["none", "token", "oauth"]


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Add(Arguments):
    name: str = Field(min_length=1, max_length=80, pattern=r"^[\w -]+$")
    url: str = Field(min_length=1, max_length=2048)
    auth: Auth = "none"
    token: str | None = Field(default=None, min_length=1, max_length=8192)
    client_id: str = Field(default="", max_length=512)
    redirect_uri: str = Field(default="", max_length=2048)


class Forget(Arguments):
    connector_id: str
    confirmed: bool = False


SCHEMAS: dict[str, type[Arguments]] = {
    "connector_add": Add,
    "connector_list": Arguments,
    "connector_forget": Forget,
}
NAMES = tuple(SCHEMAS)

DESCRIPTIONS = {
    "connector_add": "Add one of the user's own MCP servers over HTTPS (name, URL, auth). For token auth pass the token the user supplied; never repeat it. For OAuth pass client_id and redirect_uri, then give the user authorization_url to finish sign-in. Discovery runs immediately: tell the user, in their language, which tools were found, or why the connector was refused (error code).",
    "connector_list": "List the user's own MCP connectors and the plain names of their tools.",
    "connector_forget": "Remove one of the user's own MCP connectors and its credentials. Refused unless confirmed=true, which you set only after the user said yes to removing it.",
}


def failure(error: str, **details: object) -> Json:
    """A structured outcome: the model tells the user what happened, in their language."""
    return dict(error=error, **details)


def code_of(error: Exception) -> str:
    code = getattr(error, "code", "")
    return code if isinstance(code, str) and code else "connector_refused"


def declarations() -> list[dict[str, object]]:
    return [
        dict(
            type="function",
            function=dict(
                name=name,
                description=DESCRIPTIONS[name],
                parameters=schema.model_json_schema(),
            ),
        )
        for name, schema in SCHEMAS.items()
    ]


def enabled() -> bool:
    return os.environ.get("ATLAS_MCP_CONNECTORS") == "1"


async def call(tools: Any, operation: str, data: Json) -> Json:
    client = getattr(tools, "connectors", None)
    if client is None or not hasattr(client, "client"):
        return failure("dependency_unavailable")
    result = await client.client.call(operation, data)
    return dict(result)


async def add(tools: Any, args: Add) -> Json:
    identifier = str(uuid4())
    data: Json = dict(
        id=identifier,
        name=args.name,
        auth=args.auth,
        url=args.url,
        client_id=args.client_id,
        redirect_uri=args.redirect_uri,
    )
    try:
        await call(tools, "member-register", data)
    except Exception as error:
        return failure(
            code_of(error), hint="needs a public HTTPS address and valid settings"
        )
    try:
        if args.auth == "token":
            token = await call(
                tools,
                "connect-token",
                dict(connector_id=identifier, token=args.token or ""),
            )
            if token.get("state") != "connected":
                raise ValueError("connector_token_refused")
        if args.auth == "oauth":
            started = await call(tools, "oauth-start", dict(connector_id=identifier))
            return dict(
                connector_id=identifier,
                name=args.name,
                state="awaiting_sign_in",
                authorization_url=started["authorization_url"],
            )
        discovered = await call(tools, "discover", {})
        found = next(
            (item for item in discovered["connectors"] if item["id"] == identifier),
            None,
        )
        if found is None:
            raise ValueError("connector_not_found")
        return dict(
            connector_id=identifier,
            name=args.name,
            state="connected",
            tools=[tool["name"] for tool in found.get("tools", [])],
        )
    except Exception as error:
        # A connector that cannot be used is not kept half-declared.
        try:
            await call(tools, "member-forget", dict(connector_id=identifier))
        except Exception:
            pass
        code = (
            error.args[0]
            if isinstance(error, ValueError) and error.args
            else code_of(error)
        )
        return failure(str(code))


async def listing(tools: Any) -> Json:
    try:
        result = await call(tools, "discover", {})
    except Exception:
        return failure("dependency_unavailable")
    connectors = [
        dict(
            connector_id=item.get("id"),
            name=item.get("name"),
            tools=[tool["name"] for tool in item.get("tools", [])],
        )
        for item in result.get("connectors", [])
        if item.get("kind") == "personal"
    ]
    return dict(connectors=connectors)


async def forget(tools: Any, args: Forget) -> Json:
    if not args.confirmed:
        return dict(error="connector_confirmation_required")
    try:
        result = await call(
            tools, "member-forget", dict(connector_id=args.connector_id)
        )
        return dict(
            connector_id=args.connector_id,
            name=result.get("name", args.connector_id),
            state="forgotten",
        )
    except Exception:
        return failure("connector_not_found")


async def execute(tools: Any, name: str, arguments: str) -> Json:
    from pydantic import ValidationError

    if not enabled():
        return failure("connectors_disabled")
    try:
        args = SCHEMAS[name].model_validate_json(arguments or "{}")
    except ValidationError:
        return dict(
            error="invalid_tool_arguments", fields=sorted(SCHEMAS[name].model_fields)
        )
    if isinstance(args, Add):
        return await add(tools, args)
    if isinstance(args, Forget):
        return await forget(tools, args)
    return await listing(tools)
