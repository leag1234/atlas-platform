"""Check an answer's claims about this turn's actions.

The action record is built from recorded turn events, and a bounded JSON call
decides which sentences claim an action the turn did not perform. Logs carry
counts and statuses only, never answer text.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable

from packages import privacy
from services.orchestrator.source_faithfulness import acceptable

Complete = Callable[[dict[str, Any], float], Awaitable[dict[str, Any]]]

CHECK_SECONDS = 20.0
REWRITE_SECONDS = 12.0
CHECK_TOKENS = 1_500
REWRITE_TOKENS = 2_000
CHECK_BUDGET_EUR = Decimal("0.01")
REWRITE_BUDGET_EUR = Decimal("0.02")
MAX_ACTIONS = 80
MAX_CLAIMS = 20
MAX_ANSWER_CHARACTERS = 20_000

CHECK = (
    "You verify an assistant's final answer against a structured record of the "
    "actions that actually happened in this turn. Return JSON with one key "
    '"claims": an array of objects with "sentence" and "reason". Include '
    "only complete sentences that state the assistant itself performed an "
    "action absent from the record, or state success when the record shows "
    "failure. Do not include the person's actions, offers, future actions, "
    'or ordinary factual statements. If there are none, return {"claims": []}.'
)

REWRITE = (
    "Rewrite only the numbered sentences from the assistant's answer that the "
    "action record does not support. State what actually happened, or remove "
    "the unsupported action claim. Preserve the answer's language, meaning "
    "where supported, formatting, links, and every unnumbered sentence. "
    'Return JSON with one key "answer" containing the complete revised answer.'
)


@dataclass
class Report:
    status: str = "checked"
    claims: int = 0
    calls: int = 0
    cost_eur: Decimal = Decimal(0)
    seconds: float = 0.0
    failure: str = ""
    unmeasured: int = 0
    record: dict[str, Any] = field(default_factory=dict)

    def metadata(self) -> dict[str, Any]:
        return {
            "action_claims": self.status,
            "claims": self.claims,
            "calls": self.calls,
            "cost_eur": str(self.cost_eur),
            "seconds": round(self.seconds, 3),
            "failure": self.failure,
            "unmeasured": self.unmeasured,
        }


def enabled() -> bool:
    """Off unless ATLAS_ACTION_CLAIMS=on: measured on staging before any default."""
    from services.orchestrator.experiments import switch

    return switch(
        "ATLAS_ACTION_CLAIMS",
        os.environ.get("ATLAS_ACTION_CLAIMS", "off").strip().lower(),
    ) in {"1", "on"}


def _clean(value: Any, limit: int) -> str:
    return " ".join(str(value).split())[:limit]


def _tool_events(item: Any) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for step in getattr(item, "steps", []):
        if not isinstance(step, dict):
            continue
        event = step.get("event")
        if event not in {"tool_started", "tool_finished"}:
            continue
        name = _clean(step.get("tool"), 120)
        if not name:
            continue
        record: dict[str, Any] = {"name": name}
        if event == "tool_finished":
            record["ok"] = bool(step.get("ok"))
            if step.get("outcome") is not None:
                record["outcome"] = _clean(step.get("outcome"), 500)
            if step.get("message") is not None:
                record["message"] = _clean(step.get("message"), 500)
        if step.get("urls") is not None:
            urls = step.get("urls")
            if isinstance(urls, list):
                record["urls"] = [_clean(url, 500) for url in urls[:20]]
        events.append(record)
        if len(events) >= MAX_ACTIONS:
            break
    return events


def record(item: Any, deeds: Any) -> dict[str, Any]:
    """The actions this turn actually performed, from recorded data only."""
    files = [_clean(name, 300) for name in getattr(item, "files", [])[:MAX_ACTIONS]]
    artifacts = []
    for artifact in getattr(item, "artifacts", [])[:MAX_ACTIONS]:
        if isinstance(artifact, dict):
            artifacts.append(
                {
                    "name": _clean(artifact.get("name"), 300),
                    "format": _clean(artifact.get("format"), 80),
                }
            )
    documents = []
    for document in getattr(item, "documents", [])[:MAX_ACTIONS]:
        if isinstance(document, dict):
            documents.append(
                {
                    "name": _clean(document.get("name"), 300),
                    "format": _clean(document.get("format"), 80),
                }
            )
    return {
        "tools": _tool_events(item),
        "tool_names": sorted(
            str(name) for name in (getattr(deeds, "tools", None) or []) if name
        )[:MAX_ACTIONS],
        # Offered is not performed: a tool offered and never called did nothing.
        "tools_offered_not_called": sorted(
            str(name)
            for name in (getattr(deeds, "offered", None) or set())
            - set(getattr(deeds, "tools", None) or set())
            if name
        )[:MAX_ACTIONS],
        "commands": {
            "succeeded": max(0, int(getattr(item, "terminal_commands", 0) or 0)),
            "failed": max(0, int(getattr(item, "terminal_failed_commands", 0) or 0)),
        },
        "pages_fetched": sorted(
            {
                _clean(url, 500)
                for url in list(getattr(item, "retrieved_urls", []))
                + list(getattr(item, "tool_urls", []))
                if url
            }
        )[:MAX_ACTIONS],
        "files_published": files,
        "artifacts_published": artifacts,
        "documents_published": documents,
        "uploads": [
            _clean(upload.get("name"), 300)
            for upload in getattr(item, "uploads", [])[:MAX_ACTIONS]
            if isinstance(upload, dict) and upload.get("name")
        ],
        "failures": [
            _clean(error, 300)
            for error in getattr(item, "erreurs", [])[:MAX_ACTIONS]
            if error
        ],
        "work_failure": bool(getattr(item, "work_failure", None)),
    }


def eligible(request: Any, item: Any, routed: Any, deeds: Any = None) -> bool:
    """A turn whose answer could claim an action, decided from turn data."""
    if not enabled() or not str(getattr(item, "reponse", "")).strip():
        return False
    if getattr(item, "state", "") != "done":
        return False
    if getattr(request, "code_mode", False) or getattr(request, "project_id", None):
        return True
    if getattr(request, "has_attachments", False) or getattr(item, "uploads", None):
        return True
    if _tool_events(item) or getattr(item, "files", None):
        return True
    # A turn that was offered tools can claim to have used one it never called
    # ("noted and applied" with no settings call, connector trial 2026-12-07).
    if getattr(deeds, "offered", None):
        return True
    if getattr(item, "terminal_commands", 0) or getattr(
        item, "terminal_failed_commands", 0
    ):
        return True
    if getattr(item, "retrieved_urls", None) or getattr(item, "tool_urls", None):
        return True
    return bool(routed is not None and getattr(routed, "work", False))


def _cost(reply: Any) -> Decimal:
    try:
        spent = Decimal(str(reply.get("cost_eur") or 0))
    except (ArithmeticError, InvalidOperation):
        return Decimal(0)
    return spent if spent.is_finite() and spent > 0 else Decimal(0)


def _failure_cost(error: BaseException) -> Decimal | None:
    from services.orchestrator.model import refused_before_output

    if refused_before_output(error):
        return Decimal(0)
    cost = getattr(error, "cost_eur", None)
    if cost is None:
        cost = getattr(error, "measurements", {}).get("reserved_eur")
    return cost if isinstance(cost, Decimal) and cost.is_finite() else None


def _failure_code(error: BaseException) -> str:
    code = getattr(error, "code", None)
    if isinstance(code, str) and code:
        return code
    return "timeout" if isinstance(error, TimeoutError) else type(error).__name__


async def _complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
    from packages.ports import atlas_ports
    from services.orchestrator.model import GatewayModel

    return await GatewayModel.send(
        os.environ.get("ATLAS_GATEWAY_URL", atlas_ports().url("gateway")).rstrip("/")
        + "/agent/complete",
        payload,
        seconds,
    )


def _check_profile() -> str:
    from services.orchestrator.dictation_cleanup import fast_profile

    return fast_profile()


def _payload(
    messages: list[dict[str, str]], tokens: int, budget: Decimal
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "messages": messages,
        "tools": [],
        # A public profile the gateway accepts: "check" is none, and every
        # call was refused (invalid_profile) until 2026-12-08.
        "profile": _check_profile(),
        "max_tokens": tokens,
        "timeout": CHECK_SECONDS,
        "budget_eur": str(budget),
        "response_format": {"type": "json_object"},
        "reasoning_effort": "none",
        "reasoning_disabled": True,
        "sampling_temperature": 0.0,
        "single_attempt": True,
        "local_enabled": False,
    }
    if privacy.owned_only():
        payload["privacy"] = "strict"
    return payload


def _object(reply: Any) -> dict[str, Any]:
    from packages.model_json import object_content

    text = reply.get("text") if isinstance(reply, dict) else None
    if not isinstance(text, str) or not text.strip():
        return {}
    try:
        value = object_content(text)
    except (TypeError, ValueError):
        return {}
    return value


def _claims(reply: Any) -> list[dict[str, str]]:
    value = _object(reply).get("claims")
    if not isinstance(value, list):
        return []
    claims: list[dict[str, str]] = []
    for entry in value[:MAX_CLAIMS]:
        if not isinstance(entry, dict):
            continue
        sentence = _clean(entry.get("sentence"), 1_000)
        if not sentence:
            continue
        claims.append(
            {"sentence": sentence, "reason": _clean(entry.get("reason"), 300)}
        )
    return claims


def _safe_revision(original: str, revised: Any) -> str | None:
    if not isinstance(revised, str):
        return None
    revised_text: str = revised.strip()
    if not revised_text:
        return None
    if acceptable(original, revised_text):
        return None
    return revised_text


async def review(
    answer: str,
    item: Any,
    deeds: Any,
    *,
    complete: Complete | None = None,
) -> tuple[str, Report]:
    """Return the checked answer; failures keep the original answer."""
    report = Report()
    started = time.monotonic()
    if len(answer.encode()) > MAX_ANSWER_CHARACTERS:
        report.status = "failed"
        report.failure = "too_long"
        return answer, report
    action_record = record(item, deeds)
    report.record = action_record
    messages = [
        {"role": "system", "content": CHECK},
        {
            "role": "user",
            "content": json.dumps(
                {"answer": answer, "action_record": action_record},
                ensure_ascii=True,
            ),
        },
    ]
    report.calls += 1
    try:
        reply = await (complete or _complete)(
            _payload(messages, CHECK_TOKENS, CHECK_BUDGET_EUR), CHECK_SECONDS + 5
        )
    except Exception as error:  # noqa: BLE001 - never blocks delivery
        report.status = "failed"
        report.failure = _failure_code(error)
        cost = _failure_cost(error)
        if cost is None:
            report.unmeasured = 1
        else:
            report.cost_eur += cost
        report.seconds = time.monotonic() - started
        return answer, report
    report.cost_eur += _cost(reply)
    claims = _claims(reply)
    report.claims = len(claims)
    if not claims:
        report.seconds = time.monotonic() - started
        return answer, report
    numbered = "\n".join(
        f"[{number}] {claim['sentence']}\n    reason: {claim['reason']}"
        for number, claim in enumerate(claims, start=1)
    )
    messages = [
        {"role": "system", "content": REWRITE},
        {
            "role": "user",
            "content": json.dumps(
                {
                    "answer": answer,
                    "sentences": numbered,
                    "action_record": action_record,
                },
                ensure_ascii=True,
            ),
        },
    ]
    report.calls += 1
    try:
        reply = await (complete or _complete)(
            _payload(messages, REWRITE_TOKENS, REWRITE_BUDGET_EUR),
            REWRITE_SECONDS + 5,
        )
    except Exception as error:  # noqa: BLE001 - never blocks delivery
        report.status = "failed"
        report.failure = _failure_code(error)
        cost = _failure_cost(error)
        if cost is None:
            report.unmeasured += 1
        else:
            report.cost_eur += cost
        report.seconds = time.monotonic() - started
        return answer, report
    report.cost_eur += _cost(reply)
    revised = _safe_revision(answer, _object(reply).get("answer"))
    report.seconds = time.monotonic() - started
    if revised is None:
        report.status = "failed"
        report.failure = "rejected_revision"
        return answer, report
    report.status = "rewritten"
    return revised, report


def log(report: Report) -> None:
    # WARNING so that it reaches the service journal (which keeps WARNING and
    # above), like the other bounded checks: counts and statuses only.
    logging.getLogger(__name__).warning(
        json.dumps({"event": "action_claims", **report.metadata()})
    )
