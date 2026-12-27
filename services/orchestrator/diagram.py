"""Technical diagrams use text generation and the existing local Markdown viewer.

Whether a turn wants a diagram is the request router's decision
(``Decision.diagram``), never words found in the message: a word list read
"schema" in a request for a JSON schema as a diagram request, and the
completion pass then repeated the JSON answer and added a failure sentence
nobody asked for (production 383). The completion below only adds a Mermaid
block that passes the check, never the model's prose.
"""

import logging
import re
import time
from decimal import Decimal

from services.orchestrator.appearance import (
    is_spatial_drawing_request,
    spatial_drawing_instruction,
)
from services.orchestrator.chat_schema import ChatRequest
from services.orchestrator.interactions import Interaction
from services.orchestrator.loop import Limits, Message, Query, Result, Tools, run
from services.orchestrator.model import GatewayError, GatewayModel
from services.orchestrator.mermaid_check import FENCE, checked
from services.orchestrator.stream_client import Sink


def instruction() -> str:
    return (
        "\n\nTechnical diagram delivery: explain the requested subject and include a "
        "complete fenced mermaid diagram with meaningful components and connections. "
        "The chat renders Mermaid locally. Use simple flowchart syntax and quote "
        "node labels. Do not call generate_image or link to an imagined image. "
        "A promise to draw is not a diagram."
    )


def has_diagram(text: str) -> bool:
    return bool(FENCE.search(text))


async def complete_diagram(
    request: ChatRequest,
    item: Interaction,
    result: Result,
    model: GatewayModel,
    tools: Tools,
    started: float,
    cost_limit: Decimal,
    wall_clock_limit: float,
    history: list[Message],
    *,
    decided: bool,
) -> None:
    """One bounded completion may add a checked diagram, never replace the prose.

    ``decided``: the router decided the person wants a diagram. Without that
    decision the pass only repairs a diagram the answer itself wrote and that
    failed the check; it never adds a diagram nobody asked for, and never a
    notice about one. Only fenced Mermaid blocks that pass the check are taken
    from the completion: its prose (a repeat of the answer) is dropped.
    """
    from services.orchestrator.source_truth import (
        drawing_references,
        without_unretrieved,
        inline_source_markers,
        visible_sources,
    )

    def sourced(text: str) -> str:
        return inline_source_markers(
            without_unretrieved(
                text,
                set(item.retrieved_urls)
                | drawing_references(item)
                | {
                    str(chunk["source"])
                    for chunk in item.chunks_recuperes
                    if chunk.get("source")
                },
            ),
            visible_sources(item),
        )

    original = sourced(result.text)
    result.text, failures = await checked(original)
    missing = decided and not has_diagram(result.text)
    if not failures and not missing:
        return
    added: list[str] = []
    remaining = max(Decimal(0), cost_limit - result.cost)
    seconds = max(0, wall_clock_limit - (time.monotonic() - started))
    if remaining > 0 and seconds > 0:
        model.tools = []
        model.sink = None
        try:
            completion = await run(
                Query(question=request.user_text, lang=request.lang),
                model,
                tools,
                instruction()
                + (
                    "\nRepair the invalid Mermaid blocks in the previous answer."
                    if failures
                    else "\nThe previous answer has no diagram."
                )
                + " Return only the fenced mermaid diagram, with no other text.",
                Limits(
                    profile=request.model,
                    tokens=None,
                    tool_calls=0,
                    cost=remaining,
                    wall_clock=seconds,
                    has_attachments=request.has_attachments,
                    produces_files=model.produces_files,
                ),
                history=[*history, {"role": "assistant", "content": original}],
                retry_protocol=False,
            )
            result.cost += completion.cost
            if completion.state == "done" and completion.text:
                # The check drops a block it cannot accept: what is left
                # are blocks the viewer renders.
                fixed, _ = await checked(completion.text)
                added = [match[0] for match in FENCE.finditer(fixed)]
                if failures:
                    added = added[: len(failures)]
                elif added:
                    added = added[:1]
        except (GatewayError, TimeoutError):
            # Unknown provider usage stays reserved; the first answer remains usable.
            result.cost += remaining
    if added:
        result.text = result.text.rstrip() + "\n\n" + "\n\n".join(added)
    if decided and not has_diagram(result.text):
        # The person asked for a diagram (router decision): say it is missing.
        item.erreurs.append("diagram_not_produced")
        notices = {
            "en": "The diagram could not be produced; the explanation above is preserved.",
            "fr": "Le diagramme n’a pas pu être produit ; l’explication ci-dessus est conservée.",
            "de": "Das Diagramm konnte nicht erstellt werden; die Erklärung oben bleibt erhalten.",
            "es": "No se pudo producir el diagrama; se conserva la explicación anterior.",
            "it": "Non è stato possibile produrre il diagramma; la spiegazione precedente è conservata.",
        }
        result.text += "\n\n" + notices.get(request.lang, notices["en"])
    logging.getLogger(__name__).info(
        "diagram_completion decided=%s repaired=%d added=%d rendered=%s cost_eur=%s",
        decided,
        len(failures),
        len(added),
        has_diagram(result.text),
        result.cost,
    )


class DeliveryBuffer:
    """Hold diagrams and citation claims until delivery validation is complete."""

    def __init__(self, sink: Sink) -> None:
        self.sink = sink
        self.sent = ""
        self.held = False
        self.pending = ""

    async def __call__(self, event: dict[str, object]) -> None:
        delta = event.get("delta")
        content = delta.get("content") if isinstance(delta, dict) else None
        if not isinstance(delta, dict) or not isinstance(content, str):
            if event.get("phase") == "intermediate":
                # A turn that called a tool is not the answer: whatever it
                # streamed neither counts against the final text nor holds it.
                self.sent, self.pending, self.held = "", "", False
            await self.sink(event)
            return
        if self.held:
            return
        self.pending += content
        match = re.search(
            r"[`~\[]|\b(?:consult|accessed|sources?\s*:)", self.pending, re.I
        )
        if match:
            self.held = True
            content = self.pending[: match.start()]
            self.pending = ""
        else:
            # Hold only a possible split provenance word; ordinary text streams immediately.
            tail = re.search(r"\b([A-Za-zé]+)[ \t]*$", self.pending)
            end = len(self.pending)
            if tail and any(
                word.startswith(tail[1].lower())
                for word in ("consult", "accessed", "source", "sources")
            ):
                end = tail.start()
            content, self.pending = self.pending[:end], self.pending[end:]
        self.sent += content
        if content:
            await self.sink({**event, "delta": {**delta, "content": content}})

    async def finish(self, text: str) -> None:
        if text.startswith(self.sent):
            await self.sink({"delta": {"content": text[len(self.sent) :]}})


async def complete_svg(
    request: ChatRequest,
    result: Result,
    model: GatewayModel,
    tools: Tools,
    started: float,
    cost_limit: Decimal,
    wall_clock_limit: float,
    *,
    require_legend: bool,
) -> None:
    """Repair one rejected drawing within the original request's remaining budget."""
    from services.orchestrator.appearance import (
        extract_svg,
        mechanical_svg_instruction,
        simple_drawing_instruction,
    )

    reasons: list[str] = []
    parser_errors: list[str] = []
    if extract_svg(
        result.text,
        require_legend=require_legend,
        reasons=reasons,
        parser_errors=parser_errors,
    ):
        return
    # Never retry active content. A prose-only mechanical answer may intentionally
    # delegate illustration to Commons; avoid an extra model call on that route.
    if reasons[-1] in {
        "forbidden_element",
        "forbidden_attribute",
        "external_reference",
        "byte_limit",
        "element_limit",
    } or (require_legend and reasons[-1] == "missing_svg" and result.text.strip()):
        return
    remaining = max(Decimal(0), cost_limit - result.cost)
    seconds = max(0, wall_clock_limit - (time.monotonic() - started))
    if remaining <= 0 or seconds <= 0:
        return
    model.tools, model.sink = [], None
    try:
        completion = await run(
            Query(question=request.user_text, lang=request.lang),
            model,
            tools,
            (
                mechanical_svg_instruction()
                if require_legend
                else spatial_drawing_instruction()
                if is_spatial_drawing_request(request.user_text)
                else simple_drawing_instruction()
            )
            + "\nCorrect the previous drawing. Validation category: "
            + reasons[-1]
            + (". XML parser error: " + parser_errors[-1] if parser_errors else "")
            + ". Return a complete compact SVG and its explanation, with matching numbered legend when requested.",
            Limits(
                profile=request.model,
                tokens=None,
                tool_calls=0,
                cost=remaining,
                wall_clock=seconds,
                has_attachments=request.has_attachments,
                produces_files=model.produces_files,
            ),
            history=[{"role": "assistant", "content": result.text}],
            retry_protocol=False,
        )
        result.cost += completion.cost
        if completion.state == "done" and extract_svg(
            completion.text, require_legend=require_legend
        ):
            result.text = completion.text
            logging.getLogger(__name__).info("svg_repair rendered=true")
    except (GatewayError, TimeoutError):
        result.cost += remaining
