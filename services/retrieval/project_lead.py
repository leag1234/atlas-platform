"""A project led to its end: used, corrected, used again, until it holds.

The person switches this on for one project. When a turn delivered files there,
someone who did not make them uses them (services/orchestrator/critic.py); what is
proven wrong goes back to the author with its cause, and the corrected files are
tried on the same points, then looked at afresh. This module decides from what is
stored:

- something important is proven: the author corrects it, in a turn of its own;
- all of it holds: the files are looked at once more, as new;
- two fresh looks in a row prove nothing important: the project is ready, the person
  is told. One is not enough: five looks at the same faulty product found five of its
  six defects between them, one to three each. A stage takes one, since the next
  stages have the whole product used again;
- two corrections in a row that solve nothing, or the project's amount is spent: the
  person is told what is left.

There is no limit of time, steps or turns: only the amount, and the person's own.

A change of the project's own files is granted here, never anything else: every
version is kept, so it can be undone. A deletion, a command on a machine, a
repository, a connector keep their approval (project_work.Work.issue).
"""

from __future__ import annotations

import os
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from services.retrieval import project_stages
from services.retrieval.project_files import ProjectFiles
from services.retrieval.project_store import Scope

# What one review may cost, charged to the person's day like a turn.
REVIEW_EUR = Decimal("1.50")
# Corrections in a row that solve nothing.
IDLE = 2
# Looks in a row that prove nothing important before the person is told it is ready.
CLEAN = 2
# Turns this led conversation was given: their words are not the person's.
OWN_TURNS = 400
REQUEST_CHARACTERS = 12_000
# What the reviews of a conversation asked its author for, told to the next ones.
ASKED = 40


# Why a review is refused that no wait will allow (the runner's own word).
NEVER = "privacy_level"


def enabled() -> bool:
    return os.environ.get("ATLAS_SUPERVISOR_LEADS") == "1"


def ceiling() -> Decimal:
    """What one request may cost in all while it is led."""
    return Decimal(os.environ.get("ATLAS_LEAD_EUR") or "10")


class Point(BaseModel):
    """One thing that disappoints, as a reader proved it."""

    model_config = ConfigDict(extra="forbid")
    what: str = Field(max_length=600)
    seen: str = Field(default="", max_length=600)
    expected: str = Field(default="", max_length=600)
    cause: str = Field(default="", max_length=400)
    weight: Literal["blocks", "serious", "minor"] = "serious"
    about: Literal["use", "look", "missing"] = "use"
    finding: Literal["stands", "remark"] = "stands"
    # What showed it, to be done again on the corrected files (critic.Session).
    replay: str = Field(default="", max_length=6000)

    @property
    def matters(self) -> bool:
        return self.finding == "stands" and self.weight != "minor"


class Reviewed(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_id: UUID
    turn_id: UUID
    completed: bool
    points: list[Point] = Field(default_factory=list, max_length=16)
    reason: str = Field(default="", max_length=100)
    cost_eur: float = Field(default=0, ge=0, allow_inf_nan=False)
    # The stage these files deliver and the one after it, as the review read them.
    stage: str = Field(default="", max_length=project_stages.STAGE_CHARACTERS)
    following: str = Field(default="", max_length=project_stages.STAGE_CHARACTERS)


CORRECT: dict[str, str] = {
    "en": "I had what you delivered used by someone who did not make it. This does not hold:\n\n{words}\n\nCorrect the causes and keep everything that works. Try each point yourself, then publish the corrected files under the same names.",
    "fr": "J’ai fait utiliser ce que tu as livré par quelqu’un qui ne l’a pas fait. Ceci ne tient pas :\n\n{words}\n\nCorrige les causes et garde tout ce qui marche. Essaie toi-même chaque point, puis publie les fichiers corrigés sous les mêmes noms.",
    "de": "Jemand, der es nicht gemacht hat, hat benutzt, was du geliefert hast. Das hält nicht stand:\n\n{words}\n\nBehebe die Ursachen und behalte alles, was funktioniert. Probiere jeden Punkt selbst aus und veröffentliche dann die korrigierten Dateien unter denselben Namen.",
    "es": "He hecho que alguien que no lo hizo use lo que entregaste. Esto no se sostiene:\n\n{words}\n\nCorrige las causas y conserva todo lo que funciona. Prueba tú mismo cada punto y publica los archivos corregidos con los mismos nombres.",
    "it": "Ho fatto usare ciò che hai consegnato a qualcuno che non l’ha fatto. Questo non regge:\n\n{words}\n\nCorreggi le cause e conserva tutto ciò che funziona. Prova tu stesso ogni punto, poi pubblica i file corretti con gli stessi nomi.",
}
LABELS: dict[str, tuple[str, str]] = {
    "en": ("Expected", "Cause"),
    "fr": ("Attendu", "Cause"),
    "de": ("Erwartet", "Ursache"),
    "es": ("Esperado", "Causa"),
    "it": ("Atteso", "Causa"),
}

REFERENCE = "\n\nWhat was agreed with the person, in a file of the project:\n\n{text}"
STAGE = (
    "\n\nThe files deliver this stage and those ticked before it: {stage}\n"
    "The stages after it are not due yet: what they add is not missing."
)


def listed(points: list[dict[str, Any]], locale: str) -> str:
    """The points as the author reads them, worst first."""
    expected, cause = LABELS[locale]
    lines = []
    for number, point in enumerate(points, 1):
        lines.append(f"{number}. {point['what']}")
        if point.get("expected"):
            lines.append(f"   {expected}: {point['expected']}")
        if point.get("cause"):
            lines.append(f"   {cause}: {point['cause']}")
    return "\n".join(lines)


def fresh() -> dict[str, Any]:
    return dict(eur=0.0, open=[], idle=0, clean=0)


def next_step(lead: dict[str, Any], data: Reviewed) -> tuple[str, list[dict[str, Any]]]:
    """("correct" | "look" | "ready" | "stuck" | "spent" | "unread", points); what the
    next review needs is written on lead."""
    lead["eur"] = float(Decimal(str(lead["eur"])) + Decimal(str(data.cost_eur)))
    if not data.completed:
        return "unread", []
    points = [point.model_dump() for point in data.points]
    matter = [point.model_dump() for point in data.points if point.matters]
    before, again = len(lead["open"]), bool(lead["open"])
    lead["open"] = matter
    if again:
        lead["idle"] = lead["idle"] + 1 if len(matter) >= before else 0
    else:
        lead["clean"] = 0 if matter else lead.get("clean", 0) + 1
    if lead.get("clean", 0) >= (1 if data.following else CLEAN):
        return "ready", points
    if Decimal(str(lead["eur"])) >= ceiling():
        # Nothing known is left, but one look only says so.
        return ("spent", matter) if matter or again else ("ready", points)
    if not matter:
        return "look", []
    if lead["idle"] >= IDLE:
        return "stuck", matter
    # What only concerns the look goes with the first correction.
    return "correct", matter if again else points


def asked(
    before: list[dict[str, str]], points: list[dict[str, Any]]
) -> list[dict[str, str]]:
    """What the author was asked for so far, each thing once, the latest last."""
    new = {point["what"]: point["expected"] for point in points}
    kept = [item for item in before if item["what"] not in new]
    return [*kept, *(dict(what=w, expected=e) for w, e in new.items())][-ASKED:]


def grant(scope: Scope, conversation: str) -> None:
    """Apply the new versions of the project's own files that wait for the person."""
    from services.retrieval.project_proposals import Proposals

    proposals = Proposals(scope)
    for row in proposals.waiting():
        if (
            row["execution"]["proposal"]["conversation_id"] == conversation
            and row["data"]["approver_member_id"] == scope.identity.member
        ):
            proposals.decide(
                row, dict(action_digest=row["data"]["action_digest"], allow=True)
            )


def material(scope: Scope, job: dict[str, Any]) -> dict[str, Any] | None:
    """What a review reads: the person's words and the current version of each file
    the conversation delivered, its waiting changes applied first. None when it
    delivered nothing."""
    from services.retrieval.project_versions import delivered

    conversation, own = job["conversation_id"], job["own"]
    grant(scope, conversation)
    reference = project_stages.find(ProjectFiles(scope))
    expected, about = "", dict(stage="", following="")
    if reference is not None:
        text = reference[1][: project_stages.TEXT_CHARACTERS]
        about["stage"], about["following"] = project_stages.due(text, job["held"])
        expected = REFERENCE.format(text=text) + (
            STAGE.format(stage=about["stage"]) if about["stage"] else ""
        )
    files = [
        dict(
            name=file["name"],
            file_id=file["file_id"],
            version_id=file["versions"][-1]["version_id"],
            size_bytes=file["versions"][-1]["size_bytes"],
        )
        for file in delivered(scope, conversation, every=True)
        if file["versions"]
        and file["versions"][-1]["kept"]
        # What says what is expected is not what was made.
        and (reference is None or file["file_id"] != reference[0]["id"])
    ]
    if not files:
        return None
    words = [
        str(ref["text"])
        for turn in sorted(
            ProjectFiles(scope).listing("turn", conversation),
            key=lambda turn: str(turn["created_at"]),
        )
        if turn["id"] not in own
        for ref in turn["content_refs"]
        if ref["kind"] == "question"
    ]
    return dict(
        **about,
        request="\n\n".join(words)[-REQUEST_CHARACTERS:] + expected,
        files=files,
        # Whoever wrote the files does not judge them.
        model=ProjectFiles(scope).row("turn", job["turn_id"])["private"]["request"][
            "model"
        ],
        privacy=scope.project_data.get("privacy", "standard"),
    )
