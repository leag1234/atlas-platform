"""Authorized registry and credential broker; no credential crosses this boundary."""

from __future__ import annotations

import hashlib
import json
import os
import time
from typing import Any
from uuid import UUID, uuid4

from jsonschema import Draft202012Validator
from referencing import Registry
from pydantic import Field

from services.orchestrator.mcp_http import HTTP
from services.orchestrator.mcp_transport import invoke
from services.retrieval.connector_agents import CONNECTORS, Agents
from services.retrieval.connector_store import BrokerStore, Closed, Connector, allowed
from services.retrieval.project_identity import ProjectError
from services.retrieval.project_store import Scope
from services.runner.connector_gateway import Refused, check, server_notes, valid_policy


class Tool(Closed):
    name: str = Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_.-]+$")
    description: str = Field(default="", max_length=4096)
    inputSchema: dict[str, Any]
    annotations: dict[str, Any] = Field(default_factory=dict)


def readable(value: Any, indent: str = "") -> str:
    """A tool argument as a person reads it: names and values on lines, never
    the brackets of a data format. A text inside a list or a group stays on its
    own line, so it can not pass for another field of the card."""
    if isinstance(value, str):
        return value if not indent else " \u21b5 ".join(value.splitlines())
    if value is None or value == [] or value == {}:
        return "\u2014"
    if isinstance(value, dict):
        fields = [(f"{key}:", item) for key, item in value.items()]
    elif isinstance(value, list):
        fields = [("-", item) for item in value]
    else:
        return json.dumps(value, ensure_ascii=False)
    deeper = indent + "  "
    return "\n".join(
        f"{indent}{label}"
        + (
            "\n" + readable(item, deeper)
            if item and isinstance(item, (dict, list))
            else " " + readable(item, deeper)
        )
        for label, item in fields
    )


def call_details(arguments: dict[str, Any]) -> list[list[str]]:
    """What the member approves: each argument and the start of its value."""
    details = []
    for key, value in list(arguments.items())[:12]:
        text = readable(value)
        details.append([str(key)[:60], text[:300] + ("…" if len(text) > 300 else "")])
    return details


def change_details(
    policy: dict[str, Any], tools: list[dict[str, Any]], saved: dict[str, Any]
) -> list[list[str]]:
    """What the member approves when what a connector may do changes. Every name
    is shown in full: nothing is allowed that the card did not say."""
    reads = {
        tool["name"]
        for tool in tools
        if tool["annotations"].get("readOnlyHint") is True
    }
    allow, quiet = policy["allow"], policy["without_approval"]
    details = [
        [
            "Tools Atlas may use",
            "All its tools, each action that changes something on your approval"
            if allow is None
            else ", ".join(allow) or "None",
        ],
        [
            "Without asking you each time",
            ", ".join(
                name if name in reads else name + " (not marked read-only)"
                for name in quiet
            )
            or "Only the tools marked read-only",
        ],
    ]
    if policy["rules"]:
        details.append(
            [
                "Limits",
                "; ".join(
                    f"{rule['tool']}.{rule['argument']} {rule['kind']}: "
                    + ", ".join(str(value) for value in rule.get("values", []))
                    for rule in policy["rules"]
                ),
            ]
        )
    if saved:
        before = {tool["name"]: tool for tool in saved.get("tools", [])}
        after = {tool["name"]: tool for tool in tools}
        for label, names in (
            ("New tools", after.keys() - before.keys()),
            ("Removed tools", before.keys() - after.keys()),
            (
                "Changed tools",
                {n for n in after.keys() & before.keys() if after[n] != before[n]},
            ),
        ):
            if names:
                details.append([label, ", ".join(sorted(names))])
    return details


class Action(Closed):
    connector_id: str
    tool: str
    arguments: dict[str, Any]
    conversation_id: str | None = None
    # A strict privacy turn: only connectors of the member's own computers.
    local_only: bool = False
    # A turn the supervisor started again: what the stopped one did there may be
    # done already, so every action is asked, those always allowed included.
    supervised: bool = False


def check_references(value: Any, depth: int = 0) -> None:
    if depth > 32:
        raise ValueError("mcp_schema_depth")
    if isinstance(value, dict):
        for key, child in value.items():
            if key in {"$ref", "$dynamicRef"} and (
                not isinstance(child, str) or not child.startswith("#")
            ):
                raise ValueError("mcp_remote_schema_ref")
            check_references(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            check_references(child, depth + 1)


class Service:
    def __init__(self, scope: Scope, store: BrokerStore) -> None:
        self.scope, self.store = scope, store
        self.org, self.member = scope.identity.org, scope.identity.member
        # What each server listed here said about its own use (discover).
        self.notes: dict[str, str] = {}

    def connector(
        self,
        identifier: str,
        require_allow: bool = True,
        owner: str = "",
        project: bool = True,
    ) -> Connector:
        UUID(identifier)
        value = self.store.get(self.org, "connector", owner or self.member, identifier)
        personal = value is not None
        if value is None:
            value = self.store.get(self.org, "connector", "", identifier)
        if value is None:
            raise ProjectError(404, "connector_not_found")
        connector = Connector.model_validate(value)
        if require_allow:
            rule = self.store.get(self.org, "rule", self.member, identifier)
            project_grant = None
            if project and self.scope.project is not None:
                grant = self.store.get(
                    self.org, "project", self.scope.project_id, "connectors"
                )
                project_grant = grant["connectors"] if grant else []
            if not allowed(
                self.scope.policy["connector_allowlist"],
                identifier,
                rule["rule"] if rule else None,
                project=project_grant,
                personal=personal,
            ):
                raise ProjectError(403, "connector_policy_denied")
        return connector

    def token(self, connector: Connector) -> str:
        if connector.auth == "none":
            return ""
        credential = self.store.get(self.org, "credential", self.member, connector.id)
        if credential is None or credential.get("expires", 0) < time.time():
            raise ProjectError(409, "connector_account_required")
        return str(credential["token"])

    async def exchange(
        self, connector: Connector, method: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        if connector.agent_id:
            return await self.agents.exchange(
                self.agents.get(connector.agent_id),
                connector.model_dump(),
                method,
                params,
                policy=self.sent(connector, str(params.get("name", ""))),
                digest=self.agents.tools(connector.id).get("digest"),
            )
        token = self.token(connector)
        if connector.url:
            result = await HTTP(connector.url, token).exchange(method, params)
        else:
            command = json.loads(os.environ.get("ATLAS_MCP_COMMANDS", "{}"))[
                connector.command_id
            ]
            # Exact deployment allowlist: neither member nor administrator may add args/env.
            env = {"PATH": os.defpath}
            if token:
                env[str(command.get("token_env", "MCP_ACCESS_TOKEN"))] = token
            result = await invoke(
                command["command"],
                command.get("args", []),
                env,
                [token] if token else [],
                str(params.get("name", "")),
                params.get("arguments", {}),
                15,
                method=method,
            )
        return result

    @property
    def agents(self) -> Agents:
        return Agents(self)

    @staticmethod
    def policy(connector: Connector) -> dict[str, Any]:
        """What the member allowed. Without a list of theirs (allow is None) every
        tool can be called, and the approval card decides on each action that
        changes something, whatever the transport (owner decision 2026-12-31)."""
        if connector.policy is not None:
            return connector.policy
        return dict(allow=None, rules=[], without_approval=[])

    def sent(self, connector: Connector, tool: str) -> dict[str, Any]:
        """The policy one exchange runs under, as the member's computer reads it:
        there, no list means the reading tools only, so the call names its tool."""
        policy = self.policy(connector)
        allow = policy["allow"]
        return dict(
            allow=[tool] if allow is None and tool else allow, rules=policy["rules"]
        )

    def permitted(self, connector: Connector, tool: dict[str, Any]) -> bool:
        try:
            check(self.sent(connector, tool["name"]), tool, {})
        except Refused as refused:
            return refused.code != "connector_tool_not_allowed"
        return True

    async def discover(self, connector: Connector) -> list[dict[str, Any]]:
        if connector.agent_id:
            saved = self.agents.tools(connector.id)
            if saved.get("pending"):
                raise ProjectError(409, "connector_tools_changed")
            if not saved.get("digest"):
                raise ProjectError(409, "computer_offline")
            self.notes[connector.id] = server_notes(saved.get("instructions"))
            return list(saved["tools"])
        result = await self.exchange(connector, "tools/list", {})
        self.notes[connector.id] = server_notes(result.get("instructions"))
        return self.validated_tools(result.get("tools"))

    def validated_tools(self, values: Any) -> list[dict[str, Any]]:
        if not isinstance(values, list) or len(values) > 128:
            raise ValueError("mcp_discovery_limit")
        tools = []
        names: set[str] = set()
        for value in values:
            # MCP optional fields outside our declaration subset are not model authority.
            if not isinstance(value, dict):
                raise ValueError("mcp_tool_invalid")
            tool = Tool.model_validate(
                {k: v for k, v in value.items() if k in Tool.model_fields}
            )
            Draft202012Validator.check_schema(tool.inputSchema)
            check_references(tool.inputSchema)
            if tool.name in names or tool.inputSchema.get("type") != "object":
                raise ValueError("mcp_tool_schema_invalid")
            names.add(tool.name)
            tools.append(tool.model_dump())
        return tools

    def conversation(self, identifier: str | None) -> bool:
        if self.scope.project is None:
            if identifier is not None:
                raise ProjectError(403, "connector_scope_denied")
            return False
        if identifier is None:
            raise ProjectError(422, "conversation_required")
        UUID(identifier)
        from services.retrieval.project_files import ProjectFiles

        conversation = ProjectFiles(self.scope).get("conversation", identifier)
        # Legacy conversations are project-readable; only explicit privacy is private.
        shared = conversation.get("visibility") != "private"
        if not shared and conversation["owner_member_id"] != self.member:
            raise ProjectError(404, "not_found")
        return shared

    async def call(
        self, action: Action, approved: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        shared = (
            False if approved is not None else self.conversation(action.conversation_id)
        )
        connector = self.connector(action.connector_id)
        if action.local_only and not connector.agent_id:
            raise ProjectError(403, "connector_privacy_refused")
        tools = await self.discover(connector)
        tool = next((tool for tool in tools if tool["name"] == action.tool), None)
        if tool is None:
            raise ProjectError(404, "connector_tool_not_found")
        Draft202012Validator(tool["inputSchema"], registry=Registry()).validate(
            action.arguments
        )
        try:
            check(self.sent(connector, tool["name"]), tool, action.arguments)
        except Refused as refused:
            self.record("tool_completed", action, "denied")
            raise ProjectError(
                403,
                refused.code,
                ", ".join(f"{k}={v}" for k, v in sorted(refused.details.items())),
            ) from None
        policy = self.policy(connector)
        token = self.token(connector)
        if len(action.model_dump_json().encode()) > 16384:
            raise ProjectError(
                413,
                "connector_arguments_limit",
                f"Connector arguments: {len(action.model_dump_json().encode())} bytes; limit 16384 bytes",
            )
        if token and token in action.model_dump_json():
            raise ValueError("connector_secret_argument")
        digest = hashlib.sha256(
            json.dumps(
                dict(
                    # What runs without asking is not part of this action: a
                    # tool the member always allows leaves the other cards valid.
                    connector=dict(
                        connector.model_dump(exclude={"read_tools"}),
                        policy=dict(allow=policy["allow"], rules=policy["rules"]),
                    ),
                    tool=tool,
                    credential_digest=hashlib.sha256(token.encode()).hexdigest(),
                    command=json.loads(os.environ.get("ATLAS_MCP_COMMANDS", "{}")).get(
                        connector.command_id
                    )
                    if connector.command_id
                    else None,
                ),
                sort_keys=True,
            ).encode()
        ).hexdigest()
        personal = connector.kind == "personal" and shared
        # Tools the member let run without asking (the card, or connector_change),
        # else the server's read-only hint, else (while the member set no list)
        # Atlas's own reading of the tool, decide whether this call waits.
        reads = tool["annotations"].get("readOnlyHint") is True or (
            policy["allow"] is None and tool["name"] in (connector.read_tools or [])
        )
        quiet = reads or tool["name"] in policy.get("without_approval", [])
        needs_approval = personal or not quiet or (action.supervised and not reads)
        if needs_approval and approved is None:
            identifier = str(uuid4())
            # Only the member's own connector can remember "always", and a call
            # whose result the whole project sees is asked each time.
            always = (
                not personal
                and not action.supervised
                and self.store.get(self.org, "connector", self.member, connector.id)
                is not None
            )
            self.store.put(
                self.org,
                "approval",
                self.member,
                identifier,
                dict(
                    action=action.model_dump(),
                    always=always,
                    project=self.scope.identity.project,
                    conversation_id=action.conversation_id,
                    digest=digest,
                    expires=time.time() + 300,
                ),
            )
            self.record("approval_requested", action, "intent", identifier)
            return dict(
                state="approval_required",
                approval_id=identifier,
                conversation_id=action.conversation_id,
                connector=connector.name,
                action=action.tool,
                always=always,
                warning="shared" if personal else "external",
                visibility_warning="The result will be visible to every member of this project."
                if personal
                else "This action may change external data.",
                details=call_details(action.arguments),
            )
        if approved is not None and approved["digest"] != digest:
            raise ProjectError(409, "connector_configuration_changed")
        result = await self.exchange(
            connector, "tools/call", dict(name=action.tool, arguments=action.arguments)
        )
        if result.get("isError"):
            self.record("tool_completed", action, "failed")
            return dict(
                trust="untrusted",
                error="mcp_tool_error",
                data=dict(content=result.get("content", [])),
            )
        self.record("tool_completed", action, "succeeded")
        answer: dict[str, Any] = dict(trust="untrusted", data=result)
        if not reads:
            # A receipt: this call acted there, it did not only read.
            answer["acted"] = True
        return answer

    async def agent_connector(self, data: dict[str, Any]) -> dict[str, Any]:
        """A connector of the member's own computer, and the line that pairs it."""
        computer = str(data.get("computer") or "")
        if (
            not 1 <= len(computer) <= 80
            or not computer.replace(" ", "").replace("-", "").replace("_", "").isalnum()
        ):
            raise ValueError("connector_computer_invalid")
        agent, nonce = await self.agents.request(computer)
        same = [
            value
            for value in self.agents.connectors(agent["id"])
            if value["name"] == data["name"]
        ]
        if not same:
            if len(self.agents.connectors(agent["id"])) >= CONNECTORS:
                raise ProjectError(409, "connector_registry_limit")
            connector = Connector.model_validate(
                dict(
                    id=str(data["id"]),
                    name=data["name"],
                    kind="personal",
                    auth="none",
                    agent_id=agent["id"],
                )
            )
            if self.store.get(self.org, "connector", self.member, connector.id):
                raise ProjectError(409, "connector_already_registered")
            self.store.put(
                self.org, "connector", self.member, connector.id, connector.model_dump()
            )
            self.scope.event("connector_registered")
        identifier = same[0]["id"] if same else data["id"]
        return dict(
            connector_id=identifier,
            agent_id=agent["id"],
            computer=agent["name"],
            nonce=nonce,
        )

    async def reads(self, data: dict[str, Any]) -> dict[str, Any]:
        """Atlas's judgment of which tools only read, kept apart from the
        member's policy and ignored as soon as the member sets a list."""
        identifier = str(UUID(data["connector_id"]))
        value = self.store.get(self.org, "connector", self.member, identifier)
        if value is None:
            raise ProjectError(404, "connector_not_found")
        connector = Connector.model_validate(value)
        if self.policy(connector)["allow"] is not None:
            return dict(connector_id=identifier, read_tools=None)
        names = data["read_tools"]
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise ValueError("connector_policy_invalid")
        # Only tools whose server declared nothing: a declared write or a
        # destructive tool never runs without asking, whatever is sent here.
        undeclared = {
            tool["name"]
            for tool in await self.discover(connector)
            if "readOnlyHint" not in tool["annotations"]
            and tool["annotations"].get("destructiveHint") is not True
        }
        value["read_tools"] = sorted(set(names) & undeclared)
        Connector.model_validate(value)
        self.store.put(self.org, "connector", self.member, identifier, value)
        self.scope.event("connector_reads_judged")
        return dict(connector_id=identifier, read_tools=value["read_tools"])

    async def planned(self, data: dict[str, Any]) -> dict[str, Any]:
        """What a change of a connector's policy would record, checked only."""
        identifier = str(UUID(data["connector_id"]))
        value = self.store.get(self.org, "connector", self.member, identifier)
        if value is None:
            raise ProjectError(404, "connector_not_found")
        connector = Connector.model_validate(value)
        saved: dict[str, Any] = {}
        accepted = None
        if connector.agent_id:
            saved = self.agents.tools(identifier)
            if data.get("accept_tools") is True:
                accepted = saved.get("pending")
            tools = list((accepted or saved).get("tools", []))
        else:
            tools = await self.discover(connector)
        known = {tool["name"] for tool in tools}
        current = self.policy(connector)
        wanted = {
            key: data[key] if key in data else current.get(key)
            for key in ("allow", "rules", "without_approval")
        }
        if "without_approval" not in data and wanted["allow"] is not None:
            # A narrower allow list also narrows what runs without asking.
            wanted["without_approval"] = [
                name
                for name in wanted["without_approval"] or []
                if name in wanted["allow"]
            ]
        policy = valid_policy(wanted)
        unknown = sorted(
            {
                *(policy["allow"] or []),
                *policy["without_approval"],
                *(rule["tool"] for rule in policy["rules"]),
            }
            - known
        )
        if unknown:
            raise ProjectError(
                422,
                "connector_tool_not_found",
                "Unknown tools: "
                + ", ".join(unknown)
                + ". Known: "
                + ", ".join(sorted(known)),
            )
        # What the member approves is this change to this connector as it is now.
        digest = hashlib.sha256(
            json.dumps(
                [value, policy, saved.get("digest"), (accepted or {}).get("digest")],
                sort_keys=True,
            ).encode()
        ).hexdigest()
        return dict(
            connector=connector,
            value=value,
            policy=policy,
            digest=digest,
            details=change_details(policy, tools, saved if accepted else {}),
        )

    async def propose(self, data: dict[str, Any]) -> dict[str, Any]:
        """A change of what a connector may do, said in the conversation
        (docs/35, 3.3): recorded by the member's click only, never by a model."""
        data = dict(data)
        conversation = data.pop("conversation_id", None)
        self.conversation(conversation)
        plan = await self.planned(data)
        connector: Connector = plan["connector"]
        action = Action(
            connector_id=connector.id,
            tool="connector_change",
            arguments={},
            conversation_id=conversation,
        )
        identifier = str(uuid4())
        self.store.put(
            self.org,
            "approval",
            self.member,
            identifier,
            dict(
                action=action.model_dump(),
                change=data,
                project=self.scope.identity.project,
                conversation_id=conversation,
                digest=plan["digest"],
                expires=time.time() + 300,
            ),
        )
        self.record("approval_requested", action, "intent", identifier)
        return dict(
            state="approval_required",
            approval_id=identifier,
            conversation_id=conversation,
            connector=connector.name,
            action="Change what Atlas may do with this connector",
            warning="change",
            visibility_warning="Nothing changes until you approve. A tool that runs "
            "without asking shows no approval card any more.",
            details=plan["details"],
        )

    async def change(self, data: dict[str, Any], approved: str) -> dict[str, Any]:
        """Record the change the member approved, if nothing moved since."""
        plan = await self.planned(data)
        if plan["digest"] != approved:
            raise ProjectError(409, "connector_configuration_changed")
        connector: Connector = plan["connector"]
        value = plan["value"]
        if data.get("accept_tools") is True and connector.agent_id:
            self.agents.accept(value)
            # The tools are not the ones Atlas read: they are read again.
            value["read_tools"] = None
        if "without_approval" in data:
            value["read_tools"] = []
        value["policy"] = plan["policy"]
        Connector.model_validate(value)
        self.store.put(self.org, "connector", self.member, connector.id, value)
        self.scope.event("connector_policy_changed")
        return dict(
            connector_id=connector.id,
            name=connector.name,
            policy=plan["policy"],
            state=self.agents.state(value) if connector.agent_id else "connected",
        )

    def remember(self, action: Action) -> None:
        """The member's "always allow" on a card: this tool of this connector
        runs without asking from now on. Said in the conversation, it is
        changed back (connector_change)."""
        value = self.store.get(
            self.org, "connector", self.member, str(action.connector_id)
        )
        if value is None:
            raise ProjectError(404, "connector_not_found")
        policy = self.policy(Connector.model_validate(value))
        quiet = {*(policy.get("without_approval") or []), action.tool}
        value["policy"] = valid_policy(dict(policy, without_approval=sorted(quiet)))
        self.store.put(
            self.org, "connector", self.member, str(action.connector_id), value
        )
        self.scope.event("connector_policy_changed")

    def record(
        self, kind: str, action: Action, outcome: str, approval_id: str | None = None
    ) -> None:
        if self.scope.project is None:
            self.scope.event("connector_" + kind)
            return
        from services.retrieval.project_ledger import BYTE_KEYS, append

        append(
            self.scope,
            kind=kind,
            request_id=str(uuid4()),
            actor=dict(kind="member", member_id=self.member, service=None),
            resource_refs=[],
            source=dict(kind="connector", ref=action.connector_id),
            destination=dict(kind="server", ref=self.scope.project_id),
            byte_counts=dict.fromkeys(BYTE_KEYS, 0),
            outcome=outcome,
            conversation_id=action.conversation_id,
            approval_id=approval_id,
            connector=True,
        )

    async def execute(self, operation: str, data: dict[str, Any]) -> dict[str, Any]:
        fields = {
            "register": set(Connector.model_fields),
            "member-register": {
                "id",
                "name",
                "auth",
                "url",
                "client_id",
                "redirect_uri",
            },
            "member-forget": {"connector_id"},
            "member-reads": {"connector_id", "read_tools"},
            "member-change": {
                "connector_id",
                "allow",
                "rules",
                "without_approval",
                "accept_tools",
                "conversation_id",
            },
            "agent-connector": {"id", "name", "computer"},
            "agent-enrol": {"agent_id", "nonce", "host_key", "os", "arch"},
            "agent-announce": {"agent_id", "message", "signature"},
            "list": {"local_only"},
            "discover": {"local_only"},
            "member-rule": {"connector_id", "member_id", "rule"},
            "project-list": {"connectors"},
            "connect-token": {"connector_id", "token"},
            "disconnect": {"connector_id"},
            "oauth-start": {"connector_id"},
            "oauth-finish": {"connector_id", "state", "code"},
            "call": set(Action.model_fields),
            "approve": {"approval_id", "conversation_id", "allow", "always"},
            "approval-status": {"approval_id", "conversation_id"},
        }
        if operation not in fields or set(data) - fields[operation]:
            raise ValueError("connector_operation_invalid")
        if operation == "register":
            self.scope.admin()
            connector = Connector.model_validate(data)
            if self.store.get(self.org, "connector", "", connector.id) is not None:
                raise ProjectError(409, "connector_already_registered")
            if len(self.store.list(self.org, "connector")) >= 128:
                raise ProjectError(413, "connector_registry_limit")
            self.store.put(
                self.org, "connector", "", connector.id, connector.model_dump()
            )
            self.scope.event("connector_registered")
            return connector.model_dump()
        if operation == "member-register":
            connector = Connector.model_validate({**data, "kind": "personal"})
            if not connector.url:
                raise ValueError("connector_https_required")
            if (
                self.store.get(self.org, "connector", self.member, connector.id)
                is not None
                or self.store.get(self.org, "connector", "", connector.id) is not None
            ):
                raise ProjectError(409, "connector_already_registered")
            if (
                len(self.store.list(self.org, "connector", self.member))
                + len(self.store.list(self.org, "connector"))
                >= 128
            ):
                raise ProjectError(413, "connector_registry_limit")
            self.store.put(
                self.org,
                "connector",
                self.member,
                connector.id,
                connector.model_dump(),
            )
            self.scope.event("connector_registered")
            return connector.model_dump()
        if operation == "agent-connector":
            return await self.agent_connector(data)

        if operation == "agent-enrol":
            return await self.agents.enrol(data)
        if operation == "agent-announce":
            return await self.agents.announce(data)
        if operation == "member-reads":
            return await self.reads(data)
        if operation == "member-change":
            return await self.propose(data)
        if operation == "member-forget":
            identifier = str(UUID(data["connector_id"]))
            name = self.store.get(self.org, "connector", self.member, identifier)
            if name is not None and name.get("agent_id"):
                await self.agents.forget(name)
            elif not self.store.delete(self.org, self.member, identifier):
                raise ProjectError(404, "connector_not_found")
            self.scope.event("connector_forgotten")
            return dict(state="forgotten", name=name["name"] if name else identifier)
        if operation == "member-rule":
            self.scope.admin()
            connector = self.connector(
                str(data["connector_id"]), False, str(data["member_id"])
            )
            member = str(UUID(data["member_id"]))
            if (
                self.scope.db.execute(
                    "SELECT id FROM atlas_projects.members WHERE org_id=%s AND id=%s",
                    (self.org, member),
                ).fetchone()
                is None
            ):
                raise ProjectError(404, "member_not_found")
            if data["rule"] not in {"allow", "deny"}:
                raise ValueError("connector_rule_invalid")
            self.store.put(
                self.org, "rule", member, connector.id, dict(rule=data["rule"])
            )
            self.scope.event("connector_member_rule")
            return dict(state="updated")
        if operation == "project-list":
            if self.scope.project is None or self.scope.role != "owner":
                raise ProjectError(403, "permission_denied")
            identifiers = data["connectors"]
            if not isinstance(identifiers, list) or len(identifiers) > 128:
                raise ValueError("connector_list_invalid")
            for identifier in identifiers:
                self.connector(identifier, False)
                if identifier not in self.scope.policy["connector_allowlist"]:
                    raise ProjectError(403, "connector_policy_denied")
            self.store.put(
                self.org,
                "project",
                self.scope.project_id,
                "connectors",
                dict(connectors=identifiers),
            )
            self.scope.event("connector_project_list", self.scope.project_id)
            return dict(state="updated")
        if operation in {"list", "discover"}:
            groups = []
            values = self.store.list(self.org, "connector", self.member)
            own = {value["id"] for value in values}
            values.extend(self.store.list(self.org, "connector"))
            for value in values:
                if data.get("local_only") is True and not value.get("agent_id"):
                    continue
                try:
                    connector = self.connector(value["id"])
                    group: dict[str, Any] = dict(
                        id=connector.id,
                        name=connector.name,
                        kind=connector.kind,
                        auth=connector.auth,
                        own=connector.id in own,
                        judged=connector.read_tools is not None
                        or self.policy(connector)["allow"] is not None,
                    )
                    if connector.policy is not None:
                        group["policy"] = connector.policy
                    if connector.agent_id:
                        group.update(
                            transport="agent",
                            state=self.agents.state(value),
                            computer=self.agents.get(connector.agent_id)["name"],
                            policy=self.policy(connector),
                            offered=[
                                dict(
                                    name=tool["name"],
                                    read_only=tool["annotations"].get("readOnlyHint")
                                    is True,
                                    summary=tool["description"][:160],
                                )
                                for tool in self.agents.tools(connector.id).get(
                                    "tools", []
                                )
                            ],
                        )
                    if operation == "discover":
                        if connector.agent_id and group["state"] != "connected":
                            group["tools"] = []
                        else:
                            group["tools"] = [
                                tool
                                for tool in await self.discover(connector)
                                if self.permitted(connector, tool)
                            ]
                            if self.notes.get(connector.id):
                                group["instructions"] = self.notes[connector.id]
                    groups.append(group)
                except ProjectError as exc:
                    if exc.status not in {403, 409}:
                        raise
            return dict(connectors=groups)
        if operation == "approve":
            if (
                type(data.get("allow")) is not bool
                or type(data.get("always", False)) is not bool
            ):
                raise ValueError("connector_decision_required")
            identifier = str(data["approval_id"])
            pending = self.store.get(self.org, "approval", self.member, identifier)
            if (
                pending is None
                or pending["expires"] < time.time()
                or pending.get("decision") is not None
                or pending.get("claimed") is True
                or pending.get("conversation_id") != data.get("conversation_id")
            ):
                raise ProjectError(409, "connector_approval_expired")
            action = Action.model_validate(pending["action"])
            if data["allow"] and not pending.get("change"):
                self.connector(
                    action.connector_id,
                    project=pending.get("project") is None,
                )
            self.record(
                "approval_decided",
                action,
                "succeeded" if data["allow"] else "denied",
                str(data["approval_id"]),
            )
            if not data["allow"]:
                pending["decision"] = "denied"
                self.store.put(
                    self.org,
                    "approval",
                    self.member,
                    identifier,
                    pending,
                )
                return dict(
                    state="denied",
                    message="The connector was not run; no result is available.",
                )
            if data.get("always") is True:
                if not pending.get("always"):
                    raise ProjectError(409, "connector_always_unavailable")
                self.remember(action)
            pending["claimed"] = True
            self.store.put(
                self.org,
                "approval",
                self.member,
                identifier,
                pending,
            )
            try:
                result = await (
                    self.change(pending["change"], pending["digest"])
                    if pending.get("change")
                    else self.call(action, pending)
                )
            except ProjectError as exc:
                # A refusal after approval (the computer's own policy, a changed
                # tool list, a computer gone offline) reaches the model as such.
                pending["decision"] = "approved"
                pending["result"] = dict(
                    error=str(exc.body.get("error", "connector_unavailable")),
                    message=str(exc.body.get("message", "")),
                )
                self.store.put(
                    self.org,
                    "approval",
                    self.member,
                    identifier,
                    pending,
                )
                raise
            except BaseException:
                pending["decision"] = "approved"
                pending["result"] = dict(error="connector_unavailable")
                self.store.put(
                    self.org,
                    "approval",
                    self.member,
                    identifier,
                    pending,
                )
                raise
            pending["decision"] = "approved"
            pending["result"] = result
            self.store.put(
                self.org,
                "approval",
                self.member,
                identifier,
                pending,
            )
            return dict(state="approved")
        if operation == "approval-status":
            pending = self.store.get(
                self.org, "approval", self.member, str(data["approval_id"])
            )
            if (
                pending is None
                or pending["expires"] < time.time()
                or pending.get("conversation_id") != data.get("conversation_id")
            ):
                raise ProjectError(409, "connector_approval_expired")
            if pending.get("decision") is not None:
                pending = self.store.get(
                    self.org,
                    "approval",
                    self.member,
                    str(data["approval_id"]),
                    take=True,
                )
                if pending is None:
                    raise ProjectError(409, "connector_approval_expired")
                if pending["decision"] == "denied":
                    return dict(
                        state="denied",
                        message="The connector was not run; no result is available.",
                    )
                delivered: dict[str, Any] = pending["result"]
                return delivered
            return dict(state="pending")
        if operation == "call":
            return await self.call(Action.model_validate(data))
        connector = self.connector(str(data["connector_id"]), operation != "disconnect")
        if operation == "connect-token":
            token = data["token"]
            if (
                connector.auth != "token"
                or not isinstance(token, str)
                or not 1 <= len(token) <= 8192
                or any(c in token for c in "\r\n")
            ):
                raise ValueError("connector_token_invalid")
            self.store.put(
                self.org,
                "credential",
                self.member,
                connector.id,
                dict(token=token, expires=1e20),
            )
            return dict(state="connected")
        if operation == "disconnect":
            self.store.disconnect(self.org, self.member, connector.id)
            return dict(state="disconnected")
        from services.retrieval import connector_oauth

        if operation == "oauth-start":
            return await connector_oauth.start(
                self.store, self.org, self.member, connector
            )
        if operation == "oauth-finish":
            return await connector_oauth.finish(
                self.store,
                self.org,
                self.member,
                connector,
                str(data["state"]),
                str(data["code"]),
            )
        raise ProjectError(404, "connector_operation_unknown")
