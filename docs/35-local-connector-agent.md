# 35 — Local connector agent: MCP servers that live on the member's computer

Status: owner decision of 2026-12-07 (option 1, then option A below). Extends
[mcp.md](mcp.md) (member connectors and the connector broker) and section "Connected
computers" of [services/runner/README.md](../services/runner/README.md). Requirement IDs
are local to this note (`REQ-LCA-*`).

## 1. Problem

Atlas runs on a server and is used from a browser. Some MCP servers exist only on the
member's own computer: a mail client extension listening on `127.0.0.1`, a stdio bridge
in the member's home folder, a local notes or calendar application. A desktop assistant
reaches them because it runs on that computer; a server cannot open a connection to a
laptop behind a home router, a hotel network or a company firewall.

REQ-LCA-01: a member uses an MCP server of his own computer from any Atlas conversation,
without an inbound port, an administrator, or a change to his network. He chooses, tool
by tool and argument by argument, what Atlas may do with it, by saying so in the
conversation. The computer opens the connection; stopping it ends Atlas access at once.

Out of scope here: the Atlas Desktop application for macOS, which will embed the same
agent later.

## 2. What exists and what was considered

### 2.1 In Atlas

- **Member connectors** (`services/orchestrator/connector_tools.py`,
  `services/retrieval/connector_service.py`): declared in the conversation with
  `connector_add`, `connector_list`, `connector_forget`; one encrypted broker store per
  instance (AES-GCM, `connector_store.py`); discovery through `tools/list` with JSON
  Schema checks; an approval card for every call to a tool not annotated read-only;
  ledger events. Transports: public HTTPS URL, or a stdio command allow-listed by the
  operator on the server.
- **Connected computers** (`services/orchestrator/machine_connect.py`,
  `services/runner/relay.py`, `services/runner/connect.sh`, `infra/relay`): the member
  pastes one line; the computer generates a host key, enrols it once with a one-time
  token (15 minutes, HMAC-bound to member, organization and machine), and starts an
  upterm host that dials the instance relay (uptermd) over WebSocket through the
  existing HTTPS edge. Sessions are announced with a signature by the enrolled host key.
  Only the per-machine Atlas key held by the runner broker can enter. Background mode
  through a LaunchAgent or a `systemd --user` unit; "forget" removes the key from the
  relay gate and destroys the Atlas key.
- **upterm `--force-command`** (v0.41.1, Apache-2.0): every shell or exec request of a
  guest runs the command chosen by the host, with pipes when no terminal is requested;
  combined with `--no-sftp` and `--no-forwarding`, a guest can only talk to that program.
  Source: `cmd/upterm/command/host.go` in https://github.com/owenthereal/upterm.

### 2.2 Outside Atlas (survey of 2026-12-07)

| Candidate | License, activity | Verdict |
|---|---|---|
| MCP specification 2026-07-28 | open specification | Stateless; transports stdio and Streamable HTTP; custom transports allowed if they keep JSON-RPC and the lifecycle. No server-host-initiated (reverse) transport exists or is proposed (SEP-1288 WebSocket, client-dials-server, closed as dormant 2026-06-26). An outbound agent is therefore a custom relay. |
| supergateway, sparfenyuk/mcp-proxy, mcp-remote | MIT, active | Converters between stdio and HTTP; no reverse mode. mcp-remote had CVE-2025-6514 (command injection through a URL opened by a shell): never open a URL or run a command supplied by the remote side. |
| Docker MCP Gateway | MIT, active | Per-tool allowlists, containers; needs Docker on the laptop, no reverse mode. Borrowed: the per-tool allowlist. |
| IBM ContextForge `mcpgateway.reverse_proxy` | Apache-2.0, v1.1.2 (2026-11-25) | Same shape (laptop dials WSS, bearer token, heartbeat, capped backoff), but forwards every payload to the local process without filtering and depends on the whole ContextForge server. Borrowed: reconnection and heartbeat. |
| domdomegg/mcp-local-tunnel, kxlion/mcp-relay | MIT, young (13 and 0 stars) | Right shape; too young to depend on. Borrowed: per-device namespacing and a client-side tool allowlist. |
| OpenAI tunnel-client, Anthropic MCP tunnels | Apache-2.0 client / proprietary | Control planes hosted by US providers, not self-hostable. Borrowed: one fixed upstream configured on the customer side; explicit size, time and queue limits. |
| frp, chisel, rathole, bore, inlets, cloudflared, ngrok, Tailscale/Headscale | various | Byte or port tunnels: the server would get raw access to the local service (all its tools) and no MCP-level policy can be enforced on the laptop. cloudflared and ngrok are not self-hostable; inlets is commercial; bore is unencrypted; rathole has no release since 2023; Tailscale's macOS GUI is closed. Rejected. |
| GitHub Actions runner, Buildkite agent, GitLab runner | MIT | Pairing pattern copied: short registration token exchanged once for a credential bound to the agent; per-agent revocation. |
| Home Assistant Cloud (SniTun) and MCP server integration | GPL-3.0 / Apache-2.0 | Outbound connection with a short-lived credential; exposure chosen on the device by tool set and a read-only switch. |
| thunderbird-mcp (first target) | MIT, v0.11.0 | Sends and event creation open a review window in Thunderbird by default; the bypass (`skipReview`) is blocked by default. Kept as the confirmation on the device. |

Security references: MCP security best practices (2026-07-28),
https://modelcontextprotocol.io/specification/latest/basic/security_best_practices
(token passthrough forbidden; a proxy that spawns stdio commands must never take the
command from the remote side; human in the loop for sensitive operations; tool
annotations untrusted).

Other sources: https://github.com/supercorp-ai/supergateway,
https://github.com/sparfenyuk/mcp-proxy, https://nvd.nist.gov/vuln/detail/CVE-2025-6514,
https://github.com/docker/mcp-gateway, https://github.com/IBM/mcp-context-forge,
https://github.com/domdomegg/mcp-local-tunnel, https://github.com/kxlion/mcp-relay,
https://github.com/openai/tunnel-client, https://github.com/fatedier/frp,
https://github.com/jpillora/chisel, https://github.com/rathole-org/rathole,
https://github.com/ekzhang/bore, https://github.com/juanfont/headscale,
https://docs.github.com/en/rest/actions/self-hosted-runners,
https://buildkite.com/docs/agent/self-hosted/tokens,
https://www.home-assistant.io/integrations/mcp_server/,
https://github.com/TKasperczyk/thunderbird-mcp.

### 2.3 Options and decision

- **A (chosen):** reuse the connected-computer relay. The agent is a second, restricted
  upterm host on the computer, with its own keys, forced on a local MCP gateway.
- **B:** a dedicated WebSocket protocol between the agent and the instance. Narrower (no
  SSH), but a new public endpoint, long-lived connections in a Python service and a new
  pairing scheme, all of which Atlas already has. Kept as a fallback for Atlas Desktop.
- **C:** a generic tunnel. Rejected (section 2.2).

## 3. Design

### 3.1 Components

```
 member's computer                          Atlas instance
 ┌──────────────────────────────┐           ┌───────────────────────────────────────┐
 │ local MCP server (stdio)     │           │ orchestrator: connector tools, chat    │
 │   ▲  spawned per request     │           │   │ identity-bound internal calls      │
 │ atlas-connector gateway ◄────┼── forced  │ retrieval: connector broker, policy    │
 │   ▲  command of the session  │  command  │   │ signed permit                      │
 │ upterm host (outbound WSS) ──┼──────────►│ relay (uptermd) ◄── runner broker (SSH)│
 └──────────────────────────────┘   :443    └───────────────────────────────────────┘
```

- **Gateway** (`services/runner/connector_gateway.py`, Python 3.9+ standard library
  only, served by the instance and readable; checked with the Python 3.9.6 of macOS):
  reads one request from standard input,
  starts the local MCP server named in its local configuration, performs the MCP
  initialization, sends the request, writes one response line and exits. It accepts
  only `tools/list` and `tools/call`. The command it starts is fixed on the computer at
  installation; nothing the instance sends can choose or change it.
- **Installer** (`services/runner/connector.sh`, served at
  `/api/atlas/connect/connector.sh`): enrols the computer once, records which local MCP server
  each connector uses, starts upterm with `--force-command` on the gateway,
  `--no-sftp`, `--no-forwarding` and only the agent's Atlas key authorized, and
  announces the session with a signature. `--persistent` and `--stop` as for connected
  computers. It never reuses the connected-computer keys or session: a computer can be
  both, with two independent consents.
- **Broker transport `agent`** (`services/retrieval/connector_service.py`): a personal
  connector refers to an agent record (category `agent` of the broker store) and to the
  local connector name. A call becomes a runner operation `mcp` with a signed permit;
  the runner broker reaches `<session>@relay` with the agent key, exactly as it reaches a
  connected computer.

### 3.2 Pairing (REQ-LCA-02)

1. The member asks in the conversation ("connect my mail client to Atlas"). The model
   calls `connector_add` with `where: "computer"` and a name.
2. The broker creates (or reuses) the member's agent record, asks the runner broker to
   generate an ed25519 key for it, and stores the digest of a one-time nonce (15
   minutes). The tool returns one line to paste in a terminal of that computer.
3. On the computer the installer lists the MCP servers it finds in known desktop
   configuration files, by name only, and the member picks one (or gives a command).
   Nothing about other servers, and no environment value, leaves the computer.
4. Enrolment: host key and nonce, bound by HMAC to member, organization and agent. The
   relay gate admits the host key. The nonce is dead.
5. The session is announced (signed, 5-minute window, replay refused). The broker then
   lists the tools through the agent, keeps the list and its digest, and the connector
   is `connected`.

### 3.3 Policy (REQ-LCA-03)

The member says in the conversation what Atlas may do; the model records it with
`connector_change`. The policy is structured data, never text interpretation:

- `allow`: the tool names Atlas may call. Until the member declares it, only the tools
  annotated read-only are callable (some servers annotate none: thunderbird-mcp 0.9.2
  lists 29 tools without a hint, so the member names even the reading tools).
- `without_approval`: allowed tools the member said may run without being asked each
  time. Every other call to a tool not annotated read-only shows the approval card.
  Owner decision of 2026-12-07: only tools that only read may skip the card; a tool
  that writes, saves, sends, schedules or changes anything (a draft included) keeps
  its card unless the member named that very tool. The card shows each argument and
  the start of its value, so the member sees what is approved.
- `rules`: per tool and argument, one of
  - `forbid`: the argument must be absent, `false`, empty or null;
  - `one_of`: the argument must be present and equal to one of `values`;
  - `addresses`: every email address in the argument (a string with one or more
    addresses, or a list of them) must be in `values`, compared case-insensitively;
    an absent argument passes.

Enforced twice: by the broker before anything leaves the instance, and by the gateway on
the computer with the policy sent with the request (so a fault in one layer is caught by
the other). The member can restrict further on the computer in
`~/.atlas/connectors/policy.json`, per connector: `allow` (the only tools this computer
serves), `deny`, and `rules` of the same kinds. The instance cannot widen what that file
forbids; an unreadable file refuses every request.

`connector_change` records only what the member said. A model misled by a document or a
tool result could still call it to widen the instance policy; the computer's own file is
the bound such a model cannot cross, and the device's own review windows remain.
The thunderbird-mcp review window and its default `skipReview` block remain the
confirmation for sends on the device; the Atlas approval card (per call, for any tool
not annotated read-only) remains the confirmation in the conversation.

### 3.4 Tool list pinning (REQ-LCA-04)

The tool list (names, descriptions, schemas) is stored with its SHA-256 at the first
discovery. When a later discovery differs, the connector is held (`tools_changed`) and no
call goes through until the member confirms the new list in the conversation
(`connector_change` with `accept_tools: true`). This bounds tool-description poisoning
by an updated local server.

### 3.5 Availability and reconnection (REQ-LCA-05)

The tool list is served from the broker copy, so a conversation does not reach the
computer on every turn. A call to an agent whose session is not announced fails at once
with `computer_offline`, which the model reports as such. upterm reconnects by itself
after a network change or a relay restart; the background service restarts the session
and announces it again.

### 3.6 Privacy levels (REQ-LCA-06)

In the strict level (owned infrastructure only) the broker serves only `agent`
connectors: their data goes from the member's computer to the instance and the owned
model, with no third party. HTTPS connectors stay excluded from strict turns. This is the
owner decision of 2026-12-07.

### 3.7 Revocation and audit (REQ-LCA-07)

- On the computer: Ctrl-C, `--stop`, or removing `~/.atlas/connectors`.
- In the conversation: `connector_forget`. Forgetting the last connector of an agent
  removes its host key from the relay gate and destroys its Atlas key.
- Every call is recorded by the broker (connector, tool, decision, outcome, no arguments
  or results) and by the gateway in `~/.atlas/connectors/calls.log` (time, connector,
  tool, decision, SHA-256 of the arguments).

### 3.8 Threat model

| Threat | Mitigation |
|---|---|
| Prompt injection makes the model call a destructive tool | Allowlist and argument rules in two layers; approval card for every non-read-only call; device-side review windows. |
| A compromised instance drives the computer | It reaches only the gateway (forced command, no SFTP, no forwarding). The gateway starts only the locally configured server and refuses what the local policy forbids. A compromised instance can still call any tool the local policy allows: the local policy file is the member's ceiling. |
| A stolen pairing line | One use, 15 minutes, bound to member and agent. |
| Another party announces a session for this agent | Announcements are signed by the enrolled host key. |
| Tool description changes after pairing | Pinning (3.4). |
| Data of other local MCP servers | Only names are read for the menu; the gateway starts only the chosen server. |

## 4. Limits

Broker: 16 KiB per call (arguments included), 35 seconds per operation. Gateway: 64 KiB
per request line, 256 KiB per answer, 30 seconds per request (server start, initialize,
tools/list and the call). 8 connectors per computer, 4 computers per member.

## 5. Implementation

| Part | Files | Tests |
|---|---|---|
| Gateway and policy | `services/runner/connector_gateway.py` | `tests/test_connector_agent.py` (`PolicyTests`, `GatewayTests`, `CeilingTests`) |
| Installer | `services/runner/connector.sh` | `ScriptTests` |
| Runner operation `mcp` | `services/runner/api.py`, `services/runner/broker.py` | `RunnerTests` |
| Agents, pairing, pinned tools | `services/retrieval/connector_agents.py`, `services/retrieval/connector_service.py`, `services/retrieval/connector_store.py` | `BrokerTests` (real tenant database, the relay replaced by the gateway) |
| Public routes | `services/orchestrator/connector_agent.py` (`/api/atlas/connect/connector.sh`, `/api/atlas/connect/connector/gateway.py`, `/api/atlas/connect/connector/enrol`, `/api/atlas/connect/connector/announce`) | |
| Conversation tools | `services/orchestrator/connector_tools.py` (`connector_add` with `where: "computer"`, `connector_change`) | `DialogueTests` |
| Strict level | `packages/privacy.py`, `services/orchestrator/connectors.py` | `tests/test_strict_privacy_egress.py` |
| Pairing line shown verbatim | `services/orchestrator/work_machine_tools.py` (`complete_answer`), `connector_tools.pair` | `DialogueTests` |
| Chat: tools awaiting the member's choice, `mcplocal_` routing, settings group | `services/orchestrator/connectors.py` (`Selection`, `connector_call`, `offer_settings`), `services/orchestrator/tools.py` | `DialogueTests` |
| Approval card details | `services/retrieval/connector_service.py` (`call_details`), `services/orchestrator/chat-ui.js` | `BrokerTests`, `tests/test_connector_approval_card.py` |

Operator: the instance needs `ATLAS_MCP_CONNECTORS=1` and the relay of connected
computers (`ATLAS_RELAY_PUBLIC_URL`, `infra/relay/README.md`). The routes live under
`/api/atlas/connect/`, which the front door of connected computers already forwards
without a login (the tokens and the signature authenticate them): no front door change.

## 6. Live proof on staging (2026-12-07)

The owner's Mac (macOS, Python 3.9 of the system) served thunderbird-mcp 0.9.2 to the
staging instance; the member was the owner's staging account, in the chat.

Proved live:

- pairing from the chat (`connector_add`, `where: "computer"`), enrolment, the forced
  gateway session through the relay, the pinned tool list (29 tools, none annotated);
- reading and searching real mail through the gateway (`getRecentMessages`,
  `searchMessages`, in English and in French), as recorded in the computer's `calls.log`;
- permissions recorded from the member's words (`connector_change`, Work turn), including
  the owner's rule that saving a draft asks each time;
- a draft (`saveDraft`) shown on the approval card with its recipient, subject and text,
  approved, then run on the computer;
- a draft to another address refused by the computer's ceiling (`addresses` rule) and
  logged, nothing created (checked at the gateway of the computer, not through the chat).

Not proved: sending. The bridge exposed no `sendMail` (disabled in the add-on's tool
access); the owner chose to close the proof without it. The address rule and the
`skipReview` ban apply to `sendMail` exactly as to `saveDraft`.

Defects found live and fixed (one general mechanism each):

| Defect | Fix |
|---|---|
| The model retyped the one-time token of the pairing line; the computer was refused | The verbatim restoration of pairing lines (`complete_answer`) covers every Atlas pairing script and `connector_add` registers its line (#139) |
| A request for a desktop application's MCP server went to `machine_connect` (a shell) | `machine_connect` says it is not for an MCP server and points to `connector_add` (#139) |
| A connector whose tools carry no read-only hint reached the chat empty | Its group says which tools await the member's choice (#145) |
| The chat routed only `mcp_` names to the connector selection (`unknown_tool`) | One `connector_call` test for chat, project and Work (#145) |
| The model exempted every allowed tool from the approval card | Only tools that only read may skip the card (#145, owner decision) |
| The card did not show what was approved | The card lists each argument and the start of its value (#150) |
| A settings request kept in the chat was answered as done with no call | Settings tools offered in the chat (#149, #152, #155); unperformed claims are checked (#151) |

In a long chat about mail, a settings request still went unrecorded on build 265 (the
model did not take the settings group); with #155 (build 266) the same request was
recorded, and the next contact search showed its approval card.

Open: a Work turn that waits for an approval ends at its time limit
with an off-topic closing sentence; an approval stays valid 300 seconds and still runs the
call after the turn ends.
