"""Atlas connector gateway: the only program Atlas can start on this computer.

The Atlas connector agent (connector.sh) runs an upterm host whose every guest
request is forced onto this program (docs/35-local-connector-agent.md). Atlas
sends one request line on standard input; the gateway starts the MCP server
this computer configured for that connector, asks it, and writes one answer
line. It accepts tools/list and tools/call only, applies the connector's
policy (the instance's, then this computer's own ceiling), and logs every call.

Nothing Atlas sends chooses what runs here: the command of each connector is
in ~/.atlas/connectors/connectors.json, written on this computer.

Python 3.9 or later, standard library only: the instance serves this file as
it is, and Atlas imports the same policy functions to check calls before they
leave it.
"""

from __future__ import annotations

import hashlib
import json
import os
import select
import subprocess
import sys
import time
from email.utils import getaddresses
from pathlib import Path
from typing import Any, Dict, List, Optional

PROTOCOL = "2025-11-25"
REQUEST_LIMIT = 64 * 1024
RESPONSE_LIMIT = 256 * 1024
DEADLINE_S = 30.0
# Characters kept of what a server says about its own use.
NOTES_LIMIT = 2048
KINDS = ("forbid", "one_of", "addresses")
METHODS = ("tools/list", "tools/call")


class Refused(Exception):
    """A call the policy or this computer refuses; `code` is what Atlas reports."""

    def __init__(self, code: str, **details: Any) -> None:
        super().__init__(code)
        self.code, self.details = code, details


# ---- Policy: shared with the Atlas broker (services/retrieval/connector_service.py)


def server_notes(value: Any) -> str:
    """What an MCP server says about its own use (`instructions` of initialize),
    as bounded text: data about the connector, never an authority."""
    if not isinstance(value, str):
        return ""
    text = "".join(
        character if character.isprintable() or character in "\n\t" else " "
        for character in value
    ).strip()
    if len(text) <= NOTES_LIMIT:
        return text
    return text[:NOTES_LIMIT].rstrip() + "…"


def tools_digest(tools: List[Dict[str, Any]]) -> str:
    """The pinned identity of a tool list: names, descriptions, schemas, hints."""
    # Absent optional fields count as their defaults, as Atlas stores them.
    canonical = [
        {
            "name": tool.get("name"),
            "description": tool.get("description") or "",
            "inputSchema": tool.get("inputSchema"),
            "annotations": tool.get("annotations") or {},
        }
        for tool in sorted(tools, key=lambda item: str(item.get("name", "")))
    ]
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def valid_policy(policy: Any) -> Dict[str, Any]:
    """A policy as structured data: {allow: [tool] or null, rules: [rule],
    without_approval: [tool]} (tools the member let run without asking)."""
    if not isinstance(policy, dict) or set(policy) - {
        "allow",
        "rules",
        "without_approval",
    }:
        raise ValueError("connector_policy_invalid")
    allow = policy.get("allow")
    if allow is not None and (
        not isinstance(allow, list)
        or len(allow) > 128
        or not all(isinstance(name, str) and 0 < len(name) <= 64 for name in allow)
    ):
        raise ValueError("connector_policy_invalid")
    quiet = policy.get("without_approval") or []
    if (
        not isinstance(quiet, list)
        or not all(isinstance(name, str) for name in quiet)
        or (quiet and (allow is None or set(quiet) - set(allow)))
    ):
        raise ValueError("connector_policy_invalid")
    rules = policy.get("rules") or []
    if not isinstance(rules, list) or len(rules) > 64:
        raise ValueError("connector_policy_invalid")
    for rule in rules:
        if (
            not isinstance(rule, dict)
            or set(rule) - {"tool", "argument", "kind", "values"}
            or not isinstance(rule.get("tool"), str)
            or not isinstance(rule.get("argument"), str)
            or not 0 < len(rule["tool"]) <= 64
            or not 0 < len(rule["argument"]) <= 64
            or rule.get("kind") not in KINDS
            or not isinstance(rule.get("values", []), list)
            or len(rule.get("values", [])) > 64
        ):
            raise ValueError("connector_policy_invalid")
        if rule["kind"] != "forbid" and not rule.get("values"):
            raise ValueError("connector_policy_invalid")
        if rule["kind"] == "addresses" and not all(
            isinstance(value, str) and "@" in value for value in rule["values"]
        ):
            raise ValueError("connector_policy_invalid")
    return {
        "allow": None if allow is None else list(allow),
        "rules": list(rules),
        "without_approval": list(quiet),
    }


def _empty(value: Any) -> bool:
    return value is None or value is False or value == "" or value == [] or value == {}


def addresses(value: Any) -> Optional[List[str]]:
    """Every email address in a recipient argument, or None when it is not one."""
    items = value if isinstance(value, list) else [value]
    if not all(isinstance(item, str) for item in items):
        return None
    found: List[str] = []
    for item in items:
        if not item.strip():
            continue
        parsed = [address for _, address in getaddresses([item])]
        if not parsed or any("@" not in address for address in parsed):
            return None
        found.extend(address.strip().lower() for address in parsed)
    return found


def check(
    policy: Dict[str, Any],
    tool: Dict[str, Any],
    arguments: Dict[str, Any],
) -> None:
    """Raise Refused unless the policy lets this call through."""
    name = str(tool.get("name", ""))
    allow = policy.get("allow")
    if allow is None:
        # Nothing declared yet: only tools that say they read.
        hints = tool.get("annotations") or {}
        if hints.get("readOnlyHint") is not True:
            raise Refused("connector_tool_not_allowed", tool=name)
    elif name not in allow:
        raise Refused("connector_tool_not_allowed", tool=name)
    for rule in policy.get("rules") or []:
        if rule["tool"] != name:
            continue
        argument = rule["argument"]
        present = argument in arguments
        value = arguments.get(argument)
        kind = rule["kind"]
        if kind == "forbid":
            passed = not present or _empty(value)
        elif kind == "one_of":
            passed = present and any(value == allowed for allowed in rule["values"])
        else:
            permitted = {str(item).strip().lower() for item in rule["values"]}
            found = addresses(value) if present and not _empty(value) else []
            passed = found is not None and all(item in permitted for item in found)
        if not passed:
            raise Refused(
                "connector_argument_refused", tool=name, argument=argument, rule=kind
            )


def merge(server: Dict[str, Any], local: Dict[str, Any]) -> Dict[str, Any]:
    """The instance's policy narrowed by this computer's own ceiling."""
    allow = server.get("allow")
    deny = set(local.get("deny") or [])
    ceiling = local.get("allow")
    if allow is not None:
        allow = [
            name
            for name in allow
            if name not in deny and (ceiling is None or name in ceiling)
        ]
    rules = list(server.get("rules") or []) + list(local.get("rules") or [])
    # Denied tools, and tools outside this computer's own list, stay refused
    # even while the instance declared nothing (handle()).
    return {"allow": allow, "rules": rules, "deny": sorted(deny), "ceiling": ceiling}


# ---- This computer


def home() -> Path:
    return Path(
        os.environ.get(
            "ATLAS_CONNECTOR_HOME", str(Path.home() / ".atlas" / "connectors")
        )
    )


def configuration() -> Dict[str, Any]:
    path = home() / "connectors.json"
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        raise Refused("connector_not_configured_here")
    connectors = data.get("connectors") if isinstance(data, dict) else None
    if not isinstance(connectors, dict):
        raise Refused("connector_not_configured_here")
    return connectors


def local_policy(name: str) -> Dict[str, Any]:
    """This computer's ceiling for one connector (optional file, never widened)."""
    path = home() / "policy.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text()).get(name) or {}
        deny = data.get("deny") or []
        allow = data.get("allow")
        rules = valid_policy({"allow": None, "rules": data.get("rules") or []})["rules"]
        if not isinstance(deny, list) or not all(isinstance(x, str) for x in deny):
            raise ValueError
        if allow is not None and (
            not isinstance(allow, list) or not all(isinstance(x, str) for x in allow)
        ):
            raise ValueError
    except (OSError, ValueError, AttributeError):
        # An unreadable ceiling refuses everything rather than nothing.
        raise Refused("connector_local_policy_unreadable")
    return {"deny": deny, "allow": allow, "rules": rules}


def record(entry: Dict[str, Any]) -> None:
    try:
        path = home() / "calls.log"
        with open(path, "a") as stream:
            stream.write(json.dumps(entry, sort_keys=True) + "\n")
        os.chmod(path, 0o600)
    except OSError:
        pass


class Server:
    """One local MCP server over stdio, for the length of one request."""

    def __init__(self, entry: Dict[str, Any], deadline: float) -> None:
        command = entry.get("command")
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(part, str) and part for part in command)
        ):
            raise Refused("connector_not_configured_here")
        environment = dict(os.environ)
        extra = entry.get("env") or {}
        if isinstance(extra, dict):
            environment.update({str(k): str(v) for k, v in extra.items()})
        self.deadline, self.next_id = deadline, 0
        try:
            self.process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=environment,
            )
        except OSError:
            raise Refused("connector_server_unavailable")
        self.buffer = b""

    def send(self, message: Dict[str, Any]) -> None:
        try:
            assert self.process.stdin is not None
            self.process.stdin.write(json.dumps(message).encode() + b"\n")
            self.process.stdin.flush()
        except (OSError, ValueError):
            raise Refused("connector_server_unavailable")

    def line(self) -> Dict[str, Any]:
        assert self.process.stdout is not None
        stream = self.process.stdout.fileno()
        while b"\n" not in self.buffer:
            left = self.deadline - time.monotonic()
            if left <= 0:
                raise Refused("connector_timeout")
            ready, _, _ = select.select([stream], [], [], left)
            if not ready:
                raise Refused("connector_timeout")
            chunk = os.read(stream, 65536)
            if not chunk:
                raise Refused("connector_server_unavailable")
            self.buffer += chunk
            if len(self.buffer) > RESPONSE_LIMIT:
                raise Refused("connector_response_too_large")
        raw, self.buffer = self.buffer.split(b"\n", 1)
        try:
            value = json.loads(raw)
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}

    def request(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        self.next_id += 1
        identifier = self.next_id
        self.send(
            {"jsonrpc": "2.0", "id": identifier, "method": method, "params": params}
        )
        while True:
            message = self.line()
            if "method" in message and "id" in message:
                # A request from the server (roots, sampling...): not offered here.
                self.send(
                    {
                        "jsonrpc": "2.0",
                        "id": message["id"],
                        "error": {"code": -32601, "message": "Method not found"},
                    }
                )
                continue
            if message.get("id") != identifier:
                continue
            if "error" in message:
                raise Refused("connector_server_error")
            result = message.get("result")
            if not isinstance(result, dict):
                raise Refused("connector_server_error")
            return result

    def start(self) -> Dict[str, Any]:
        hello = self.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL,
                "capabilities": {},
                "clientInfo": {"name": "atlas-connector", "version": "1"},
            },
        )
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return hello

    def close(self) -> None:
        try:
            if self.process.stdin is not None:
                self.process.stdin.close()
            self.process.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            self.process.kill()
            self.process.wait()


def listing(server: Server) -> List[Dict[str, Any]]:
    tools: List[Dict[str, Any]] = []
    cursor = None
    for _ in range(16):
        params: Dict[str, Any] = {"cursor": cursor} if cursor else {}
        result = server.request("tools/list", params)
        page = result.get("tools")
        if not isinstance(page, list):
            raise Refused("connector_server_error")
        tools.extend(item for item in page if isinstance(item, dict))
        cursor = result.get("nextCursor")
        if not cursor:
            return tools
    raise Refused("connector_server_error")


def handle(request: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(request, dict) or request.get("v") != 1:
        raise Refused("connector_request_invalid")
    name, method = request.get("connector"), request.get("method")
    params = request.get("params") or {}
    if (
        not isinstance(name, str)
        or method not in METHODS
        or not isinstance(params, dict)
    ):
        raise Refused("connector_request_invalid")
    entry = configuration().get(name)
    if not isinstance(entry, dict):
        raise Refused("connector_not_configured_here", connector=name)
    try:
        server_policy = valid_policy(
            request.get("policy") or {"allow": None, "rules": []}
        )
    except ValueError:
        raise Refused("connector_request_invalid")
    policy = merge(server_policy, local_policy(name))
    server = Server(entry, time.monotonic() + DEADLINE_S)
    try:
        hello = server.start()
        tools = listing(server)
        if method == "tools/list":
            # The whole list: Atlas pins it; the policy decides calls, not discovery.
            listed: Dict[str, Any] = {"tools": tools, "digest": tools_digest(tools)}
            notes = server_notes(hello.get("instructions"))
            if notes:
                listed["instructions"] = notes
            return listed
        expected = request.get("digest")
        if expected != tools_digest(tools):
            raise Refused("connector_tools_changed")
        tool_name, arguments = params.get("name"), params.get("arguments") or {}
        if not isinstance(arguments, dict):
            raise Refused("connector_request_invalid")
        tool = next((item for item in tools if item.get("name") == tool_name), None)
        if tool is None:
            raise Refused("connector_tool_not_found", tool=tool_name)
        if tool_name in policy["deny"] or (
            policy["ceiling"] is not None and tool_name not in policy["ceiling"]
        ):
            raise Refused("connector_tool_not_allowed", tool=tool_name)
        check(policy, tool, arguments)
        return server.request("tools/call", {"name": tool_name, "arguments": arguments})
    finally:
        server.close()


def main() -> int:
    started = time.time()
    raw = sys.stdin.buffer.readline(REQUEST_LIMIT + 1)
    entry: Dict[str, Any] = {"at": int(started)}
    try:
        if len(raw) > REQUEST_LIMIT:
            raise Refused("connector_request_invalid")
        try:
            request = json.loads(raw)
        except ValueError:
            raise Refused("connector_request_invalid")
        if isinstance(request, dict):
            given = request.get("params")
            params: Dict[str, Any] = given if isinstance(given, dict) else {}
            entry.update(
                connector=request.get("connector"),
                method=request.get("method"),
                tool=params.get("name"),
                arguments_sha256=hashlib.sha256(
                    json.dumps(params.get("arguments"), sort_keys=True).encode()
                ).hexdigest(),
            )
        answer: Dict[str, Any] = {"result": handle(request)}
        entry["decision"] = "done"
    except Refused as refused:
        answer = {"error": dict(refused.details, code=refused.code)}
        entry.update(decision="refused", code=refused.code)
    entry["elapsed_ms"] = int((time.time() - started) * 1000)
    if entry.get("method") is not None:
        record(entry)
    text = json.dumps(answer)
    if len(text) > RESPONSE_LIMIT:
        text = json.dumps({"error": {"code": "connector_response_too_large"}})
    sys.stdout.write(text + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
