"""Which of a connector's tools only read, so they run without asking.

Owner decision 2026-12-21: a connector's reading tools run without an approval
card; anything that may change something keeps the card. A tool that declares
`readOnlyHint` already decides this in the broker. Many servers declare
nothing, which made every call wait for an approval. For those, the model reads
each tool's own name, description and input schema once and says whether
calling it only retrieves information. The answer is recorded on the connector,
apart from the member's own policy, and is ignored as soon as the member lists
the tools allowed: what the member says always wins. A connector is judged once. Doubt means
"changes something", so the card stays; no usable answer means the connector is
judged again on a later turn, with the card meanwhile.
"""

from __future__ import annotations

import json
import logging
from decimal import Decimal
from typing import Any

log = logging.getLogger(__name__)

CLASSIFY_SECONDS = 20.0
CLASSIFY_BUDGET_EUR = Decimal("0.01")
MAX_TOOLS = 64

INSTRUCTION = (
    "You decide, for each tool of an external service, whether calling it only "
    "reads. A tool only reads when, from its name, description and parameters, "
    "calling it can do nothing but retrieve or compute information: it creates, "
    "changes, deletes, sends, publishes, schedules, buys, starts or stops "
    "nothing, anywhere. When that is not clear, the tool changes something. "
    'Answer in JSON: {"tools": [{"name": "...", "reads_only": true or false}]}, '
    "one entry per tool, the names exactly as given."
)


def undeclared(tool: dict[str, Any]) -> bool:
    """A tool whose server said nothing about its effect."""
    annotations = tool.get("annotations") or {}
    return (
        "readOnlyHint" not in annotations
        and annotations.get("destructiveHint") is not True
    )


def described(tools: list[dict[str, Any]]) -> str:
    return json.dumps(
        [
            dict(
                name=tool["name"],
                description=str(tool.get("description", ""))[:1000],
                parameters=tool.get("inputSchema", {}),
            )
            for tool in tools[:MAX_TOOLS]
        ],
        ensure_ascii=False,
    )[:24000]


async def _complete(payload: dict[str, Any]) -> dict[str, Any]:
    import os

    from packages.ports import atlas_ports
    from services.orchestrator.model import GatewayModel

    return await GatewayModel.send(
        os.environ.get("ATLAS_GATEWAY_URL", atlas_ports().url("gateway")).rstrip("/")
        + "/agent/complete",
        payload,
        CLASSIFY_SECONDS,
    )


async def reading_tools(tools: list[dict[str, Any]]) -> list[str] | None:
    """Names of the tools the model judged to only read; None when no usable
    answer came (judged again on a later turn)."""
    from packages.model_json import object_content
    from services.orchestrator.dictation_cleanup import fast_profile

    if not tools:
        return []
    payload: dict[str, Any] = {
        "messages": [
            {"role": "system", "content": INSTRUCTION},
            {"role": "user", "content": described(tools)},
        ],
        "tools": [],
        "profile": fast_profile(),
        "max_tokens": 2000,
        "timeout": CLASSIFY_SECONDS,
        "budget_eur": str(CLASSIFY_BUDGET_EUR),
        "response_format": {"type": "json_object"},
        "reasoning_effort": "none",
        "reasoning_disabled": True,
        "sampling_temperature": 0.0,
        "single_attempt": True,
        "local_enabled": False,
    }
    try:
        reply = await _complete(payload)
        value = object_content(str(reply.get("text") or ""))
    except Exception as error:  # the card stays: never a reason to fail a turn
        log.info("connector_effects unavailable: %s", type(error).__name__)
        return None
    names = {tool["name"] for tool in tools}
    entries = value.get("tools") if isinstance(value, dict) else None
    if not isinstance(entries, list):
        return None
    return sorted(
        entry["name"]
        for entry in entries
        if isinstance(entry, dict)
        and entry.get("reads_only") is True
        and entry.get("name") in names
    )


async def settle(client: Any, groups: list[dict[str, Any]]) -> None:
    """Judge, once, the member's own connectors not yet judged or set."""
    for group in groups:
        if (
            not group.get("own")
            or group.get("judged")
            # A computer that is not there gives no tools: nothing to read yet.
            or not group.get("tools")
        ):
            continue
        tools = [tool for tool in group.get("tools", []) if undeclared(tool)]
        reading = await reading_tools(tools) if tools else []
        if reading is None:
            continue
        try:
            await client.call(
                "member-reads", dict(connector_id=group["id"], read_tools=reading)
            )
        except Exception as error:
            log.info("connector_effects not recorded: %s", type(error).__name__)
            continue
        group["judged"] = True
        log.info(
            "connector_effects judged connector=%s undeclared=%d reading=%d",
            group["id"],
            len(tools),
            len(reading),
        )
