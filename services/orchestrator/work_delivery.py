"""A Work turn asked for a file publishes it, or says plainly that it did not.

Staging battery 2026-11-20: a project Work turn asked for a five-slide PowerPoint
file answered "the PowerPoint presentation was generated successfully ... the
file contains 5 slides" with the slide texts, and no deliverable existed. The
final answer of a Work turn was accepted whatever the turn had published: only a
requested run held it (work_execution.py), and the closing instruction applies
only after a publication (work_closing.py).

T8 (code does and checks, the model decides): whether the requested file exists
is a fact the code holds, the receipts of this turn's publications
(tools.deliverables: a receipt is added only once publish_document stored and
verified the file, of the format the request names). Like a requested run:

- the first final answer while the file is still missing goes back to the model
  once, with the fact (no file was published in this turn) and what to do:
  publish it with publish_document, or say plainly that it was not created;
- if the turn still ends without the file, the answer starts with a notice
  written by code, in the person's language: the file was not created, and why
  (no publication was made, or the publication failed); the lines of the answer
  that announce a file are left out (file_content.answer_content), and the
  content stays as an inline fallback.

The model's words are never searched to decide: the notice depends only on the
receipts and on the publication errors of the turn.

Carried through (staging 2026-12-25, failed Work sessions): the model often
ended its turn right after a publication refusal (a use or a render refusal),
once after it had fixed and used its file twice, with 700 s of the turn left.
The single send-back was spent and the turn ended without the file. While the
file is pending and the turn can still afford one more round and a
publication, a final answer goes back each time with a message built by code
from the turn's state: the file is still not published, the refusal codes the
tools returned, and the next call (publish the workspace file at its path,
after using it when its current content has no use, or build the file and
publish it). It stops, and the turn ends with the notice as before, when:

- the turn can no longer afford a round (time: project_document_tools
  .repair_fits; cost and model calls: loop.turn_budget);
- MAX_IDLE consecutive send-backs were answered without any tool call: the
  model will not act;
- the same refusal came back MAX_SAME_REFUSAL times for unchanged content:
  another round would get it again.

ATLAS_DELIVERY_PERSIST=0 restores the single send-back.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections.abc import Callable, Sequence
from decimal import Decimal
from pathlib import PurePosixPath
from typing import Any

from services.orchestrator import waits_for_person

log = logging.getLogger(__name__)

# The tool that delivers a requested file (work_closing.PUBLISHING).
PUBLISHING = "publish_document"
# Set on the request when a Work turn ended without its requested file: the
# chat's plan then closes as stopped, its delivery step not done (chat_work.py).
MISSING_KEY = "work_file_missing"
# Planning is not progress toward the file (code_mode.before_final).
PLANNING = "update_plan"
# Consecutive send-backs answered without a tool call before the turn ends:
# the first may be a misreading of the message; a second answer without any
# call after an explicit "make this call now" is a refusal to act, and each
# further round costs a whole model call.
MAX_IDLE = 2
# The same refusal for the same content, at this many send-backs: refusals
# are made by code from the content, so unchanged content gets it again.
MAX_SAME_REFUSAL = 2
# Model rounds one more attempt needs: the call that publishes, then the
# closing answer.
ROUNDS_NEEDED = 2
# Refusals named in the message, at most.
CODES_SHOWN = 4

NOT_CREATED = {
    "fr": "**Le fichier demandé{name} n'a pas été créé** : {why}. Aucun fichier n'est disponible au téléchargement ; le contenu ci-dessous n'existe que dans cette réponse.",
    "en": "**The requested file{name} was not created**: {why}. No file is available for download; the content below exists only in this answer.",
    "de": "**Die angeforderte Datei{name} wurde nicht erstellt**: {why}. Keine Datei steht zum Herunterladen bereit; der folgende Inhalt existiert nur in dieser Antwort.",
    "es": "**El archivo solicitado{name} no se ha creado**: {why}. No hay ningún archivo para descargar; el contenido siguiente solo existe en esta respuesta.",
    "it": "**Il file richiesto{name} non è stato creato**: {why}. Nessun file è disponibile per il download; il contenuto seguente esiste solo in questa risposta.",
}
WHY = {
    "fr": {
        "not_published": "aucune publication de fichier n'a été faite pendant ce tour",
        "failed": "sa publication a échoué pendant ce tour",
    },
    "en": {
        "not_published": "no file was published in this turn",
        "failed": "its publication failed in this turn",
    },
    "de": {
        "not_published": "in diesem Durchgang wurde keine Datei veröffentlicht",
        "failed": "ihre Veröffentlichung ist in diesem Durchgang fehlgeschlagen",
    },
    "es": {
        "not_published": "no se publicó ningún archivo en este turno",
        "failed": "su publicación falló en este turno",
    },
    "it": {
        "not_published": "in questo turno non è stato pubblicato alcun file",
        "failed": "la sua pubblicazione non è riuscita in questo turno",
    },
}
# Only the content is kept when the answer was nothing but announcements.
EMPTY = {
    "fr": "Aucun contenu n'a été produit pour cette demande.",
    "en": "No content was produced for this request.",
    "de": "Für diese Anfrage wurde kein Inhalt erstellt.",
    "es": "No se produjo ningún contenido para esta solicitud.",
    "it": "Per questa richiesta non è stato prodotto alcun contenuto.",
}

# A file name the request gives (presentation.pptx): named in the notice.
_FILE_NAME = re.compile(
    r"(?<![\w/.-])([\w-][\w.-]{0,80}\.(?:pptx|docx|xlsx|pdf|csv|md|txt|html))\b", re.I
)


def file_instruction(suffix: str | None, failure: str = "") -> str:
    """What the model is told, once, with a final answer and no file."""
    kind = f"a {suffix.lstrip('.').upper()} file" if suffix else "a file"
    fact = (
        f"The publication of the file failed ({failure[:300]})."
        if failure
        else "publish_document was not called successfully in this turn."
    )
    return (
        f"The user asked for {kind}, and no file has been published in this turn: "
        f"{fact} Nothing was created, generated or saved, and the user has no file. "
        "Create it now with publish_document (call switch_tool_group first if "
        "another group is selected), then answer. If it cannot be created, say "
        "plainly, in the language of the user's message, that the file was not "
        "created and why, and give its content in the answer. Never say that a "
        "file was created, generated or saved unless publish_document returned it."
    )


def persist_enabled() -> bool:
    return os.environ.get("ATLAS_DELIVERY_PERSIST", "1") != "0"


def refusal_code(error: str) -> str:
    """The machine code a tool error starts with, or "refused".

    Tool refusals start with a snake_case code ("use_not_shown: ..."); a
    message without one is named by the generic code, never quoted.
    """
    head = error.strip().split(":", 1)[0].strip()
    plain = head.replace("_", "")
    if (
        "_" in head
        and 0 < len(head) <= 60
        and head.isascii()
        and plain.isalnum()
        and plain.lower() == plain
    ):
        return head
    return "refused"


def requested_name(question: str) -> str:
    """The file name the request gives, or an empty string."""
    found = _FILE_NAME.search(question)
    return found.group(1) if found else ""


def file_guard(tools: Any, model: Any) -> DeliverableGuard | None:
    """The guard of a Work turn that asked for a file, or None."""
    if getattr(model, "file_requested", False) is not True:
        return None
    pending = getattr(getattr(tools, "selection", None), "deliverable_pending", None)
    if not callable(pending):
        return None
    failures = getattr(tools, "validation_failures", None)
    return DeliverableGuard(
        lambda: bool(pending()),
        getattr(tools, "requested_suffix", None),
        lambda: failures if isinstance(failures, dict) else {},
        tools,
    )


def declared_file_guard(tools: Any, model: Any) -> DeliverableGuard | None:
    """The guard of a routed Work skill that declares that it delivers files."""
    if getattr(model, "file_requested", False) is not True:
        return None
    routed_skill = getattr(tools, "routed_skill", None)
    entries = getattr(getattr(tools, "skills", None), "entries", None)
    if not isinstance(routed_skill, str) or not isinstance(entries, dict):
        return None
    if entries.get(routed_skill, {}).get("delivers") != "files":
        return None
    failures = getattr(tools, "validation_failures", None)
    asked = getattr(tools, "not_published", None)
    return DeliverableGuard(
        # A new version that waits for the person, or that they declined, is an
        # answer to the request: it is not published a second time.
        lambda: not (tools.deliverables or (isinstance(asked, list) and asked)),
        None,
        lambda: failures if isinstance(failures, dict) else {},
        tools,
    )


class DeliverableGuard:
    """Holds the final answer of a file request until the file is published."""

    def __init__(
        self,
        pending: Callable[[], bool],
        suffix: str | None,
        failures: Callable[[], dict[str, str]] = dict,
        tools: Any = None,
    ) -> None:
        self.pending = pending
        self.suffix = suffix
        self.failures = failures
        self.tools = tools
        self.reminded = False
        self.persist = persist_enabled()
        # Send-backs made, consecutive ones answered without a tool call, and
        # the calls made up to the last one.
        self.sends = 0
        self.idle = 0
        self.calls_seen = 0
        # Publication attempts up to the last send-back; the last refusal seen
        # after an attempt (code, content) and how many times in a row.
        self.publications_seen = 0
        self.last_refusal: tuple[str, str] | None = None
        self.same_refusal = 0
        self.abandoned: str | None = None

    def failure(self) -> str:
        return str(self.failures().get(PUBLISHING) or "")

    def offer(self) -> str:
        """The other way to end: a question, or a plan asked for first."""
        return waits_for_person.OFFER if waits_for_person.offered(self.tools) else ""

    def next_step(self, executed: Sequence[str] = ()) -> str | None:
        """The instruction to send back with a final answer, or None.

        executed names each tool call of the turn so far, once per call.
        """
        if not self.pending():
            return None
        if not self.persist:
            if self.reminded:
                return None
            self.reminded = True
            return file_instruction(self.suffix, self.failure()) + self.offer()
        if self.abandoned is not None:
            return None
        calls = [name for name in executed if name != PLANNING]
        if self.sends:
            self.idle = self.idle + 1 if len(calls) <= self.calls_seen else 0
        self.calls_seen = len(calls)
        self.observe_refusal(list(executed).count(PUBLISHING))
        reason = self.stop_reason()
        if reason == "turn_budget" and not self.sends:
            # No round to spare: the single send-back of before, then the end.
            self.reminded = True
            self.sends = 1
            return file_instruction(self.suffix, self.failure()) + self.offer()
        if reason is not None:
            self.abandon(reason)
            return None
        self.reminded = True
        self.sends += 1
        codes = self.refusal_codes()
        log.warning(
            json.dumps(
                {
                    "event": "delivery_continued",
                    "sends": self.sends,
                    "idle": self.idle,
                    "same_refusal": self.same_refusal,
                    "codes": codes,
                }
            )
        )
        return continuation(self.suffix, codes, self.next_call()) + self.offer()

    def observe_refusal(self, publications: int) -> None:
        """Count a refusal seen again for the same content after an attempt."""
        failure = self.failure()
        if failure and publications > self.publications_seen:
            seen = (refusal_code(failure), self.content_mark(failure))
            self.same_refusal = (
                self.same_refusal + 1 if seen == self.last_refusal else 1
            )
            self.last_refusal = seen
        self.publications_seen = publications

    def content_mark(self, failure: str) -> str:
        """The refusal and the workspace contents it was given, as one hash."""
        from services.orchestrator import use_evidence

        evidence = use_evidence.of(self.tools)
        known = sorted(evidence.known.items()) if evidence is not None else []
        return hashlib.sha256(
            json.dumps([failure, known], default=str).encode()
        ).hexdigest()

    def stop_reason(self) -> str | None:
        if self.idle >= MAX_IDLE:
            return "no_tool_call"
        if self.same_refusal >= MAX_SAME_REFUSAL:
            return "same_refusal"
        if not self.affordable():
            return "turn_budget"
        return None

    def abandon(self, reason: str) -> None:
        self.abandoned = reason
        log.warning(
            json.dumps(
                {
                    "event": "delivery_abandoned",
                    "reason": reason,
                    "sends": self.sends,
                    "idle": self.idle,
                    "same_refusal": self.same_refusal,
                }
            )
        )

    def affordable(self) -> bool:
        """Whether the turn can still pay one more attempt: the time of a
        writing call and a publication (repair_fits), the model rounds and
        their cost. A measure the turn does not have is not a limit."""
        from services.orchestrator.project_document_tools import (
            PUBLISH_RESERVE_SECONDS,
            repair_fits,
        )

        tools = self.tools
        if tools is None:
            return True
        if not repair_fits(tools, PUBLISH_RESERVE_SECONDS):
            return False
        calls_left = getattr(tools, "model_calls_left", None)
        if type(calls_left) is int and calls_left < ROUNDS_NEEDED:
            return False
        cost_left = getattr(tools, "turn_cost_left", None)
        round_cost = getattr(tools, "round_cost", None)
        if isinstance(cost_left, Decimal) and isinstance(round_cost, Decimal):
            return cost_left >= round_cost * ROUNDS_NEEDED
        return True

    def refusal_codes(self) -> list[str]:
        """The codes of the tool errors still open, the publication's first."""
        failures = self.failures()
        names = sorted(failures, key=lambda name: name != PUBLISHING)
        return [
            f"{name}: {refusal_code(str(failures[name]))}"
            for name in names[:CODES_SHOWN]
            if failures[name]
        ]

    def next_call(self) -> str:
        """The next call, from the workspace state the use evidence holds."""
        from services.orchestrator import use_evidence

        evidence = use_evidence.of(self.tools)
        path = workspace_file(evidence, self.suffix) if evidence else ""
        if not path or evidence is None:
            kind = self.suffix.lstrip(".").upper() + " file" if self.suffix else "file"
            return (
                f"build the {kind} in the workspace, then call publish_document "
                "with its path."
            )
        content = evidence.known.get(path)
        if content is None or not evidence.of_content(path, content):
            return (
                f"use the file at {path} with use_file as the person will "
                f"(its current content has no use yet), then call "
                f"publish_document with path {path}."
            )
        return f"call publish_document with path {path}."

    @property
    def missing(self) -> bool:
        return self.pending()

    def answer(self, text: str, lang: str, question: str) -> tuple[str, bool]:
        """The final answer, led by the not-created notice when the file is missing."""
        if not self.missing:
            return text, False
        from services.orchestrator.file_content import answer_content

        language = lang if lang in NOT_CREATED else "en"
        name = requested_name(question)
        notice = NOT_CREATED[language].format(
            name=f" ({name})" if name else "",
            why=WHY[language]["failed" if self.failure() else "not_published"],
        )
        content = answer_content(text, preserve_code=True)
        return "\n\n".join((notice, content.strip() or EMPTY[language])), True


def workspace_file(evidence: Any, suffix: str | None) -> str:
    """The workspace file the publication is about, or an empty string.

    The copy the last publication wrote first, then a file refused for want
    of a use, a copy written earlier, a file seen in the workspace: of the
    requested format when one is known, never in the harness's own area.
    """
    from services.orchestrator.use_evidence import deliverable_suffixes, harness_file

    wanted = {suffix.lower()} if suffix else deliverable_suffixes()
    ordered = [
        *([evidence.last_placed] if evidence.last_placed else []),
        *sorted(evidence.refused),
        *sorted(evidence.placed),
        *evidence.known,
    ]
    for path in ordered:
        if harness_file(path):
            continue
        if PurePosixPath(path).suffix.lower() not in wanted:
            continue
        return str(path)
    return ""


def continuation(suffix: str | None, codes: list[str], next_call: str) -> str:
    """What the model is told with a final answer while the file is pending."""
    kind = f"a {suffix.lstrip('.').upper()} file" if suffix else "a file"
    refused = f" The last refusals received: {'; '.join(codes)}." if codes else ""
    return (
        f"The user asked for {kind}, and no file has been published in this "
        f"turn: publish_document has not returned it, so the user has no file "
        f"yet.{refused} Next call: {next_call} Make that call now (call "
        "switch_tool_group first if another group is selected); the turn is "
        "not over while the file is not published. If a refusal names "
        "something to change, change it, then publish again. Never say that "
        "a file was created, generated or saved unless publish_document "
        "returned it."
    )
