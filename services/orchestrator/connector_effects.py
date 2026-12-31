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

import asyncio
import json
import logging
from decimal import Decimal
from typing import Any

log = logging.getLogger(__name__)

CLASSIFY_SECONDS = 20.0
CLASSIFY_BUDGET_EUR = Decimal("0.01")
MAX_TOOLS = 64
# What one question holds. A server with many tools is judged in several
# questions asked together: one question for all of them went past its own cost
# limit and was cut in the middle of a tool, so nothing was judged and every
# reading asked for an approval (a mail server of 30 tools, 2026-12-31).
PART_CHARACTERS = 8000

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


def described(tool: dict[str, Any]) -> str:
    """One tool as the model reads it, whole: past the size of a question, its
    parameters are given by name only."""
    parameters = tool.get("inputSchema", {})
    entry = dict(
        name=tool["name"],
        description=str(tool.get("description", ""))[:1000],
        parameters=parameters,
    )
    text = json.dumps(entry, ensure_ascii=False)
    if len(text) > PART_CHARACTERS:
        names = [str(name)[:64] for name in parameters.get("properties") or {}]
        text = json.dumps(dict(entry, parameters=names[:64]), ensure_ascii=False)
    return text


def parts(tools: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """The tools in questions of a bounded size, no tool cut in two."""
    found: list[list[dict[str, Any]]] = []
    size = 0
    for tool in tools[:MAX_TOOLS]:
        length = len(described(tool)) + 2
        if not found or size + length > PART_CHARACTERS:
            found.append([])
            size = 0
        found[-1].append(tool)
        size += length
    return found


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
    """Names of the tools the model judged to only read; None when a part had no
    usable answer (all are judged again on a later turn)."""
    answers = await asyncio.gather(*(read_part(part) for part in parts(tools)))
    reading: list[str] = []
    for answer in answers:
        if answer is None:
            return None
        reading.extend(answer)
    return sorted(reading)


async def read_part(tools: list[dict[str, Any]]) -> list[str] | None:
    from packages.model_json import object_content
    from services.orchestrator.dictation_cleanup import fast_profile

    payload: dict[str, Any] = {
        "messages": [
            {"role": "system", "content": INSTRUCTION},
            {
                "role": "user",
                "content": "[" + ", ".join(described(tool) for tool in tools) + "]",
            },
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
        log.warning("connector_effects unavailable: %s", error)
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
        log.warning(
            "connector_effects judged connector=%s undeclared=%d reading=%d",
            group["id"],
            len(tools),
            len(reading),
        )
