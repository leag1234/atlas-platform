"""The reference of a project seen through: a file of the project, with its stages.

A long project was held in one turn's plan and forgotten with it. The author
writes what is expected in a file the person can read and change; every turn of
the project reads it as it stands. Its stages are the lines of a task list, so
the code knows which one is due, and only a stage tried by someone who did not
make it is ticked (project_lead.py): a tick written by the author counts for
nothing."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from services.retrieval.project_files import ProjectFiles
from services.retrieval.project_identity import ProjectError

log = logging.getLogger(__name__)
NAMES: dict[str, str] = {
    "en": "Specification.md",
    "fr": "Cahier des charges.md",
    "de": "Lastenheft.md",
    "es": "Especificaciones.md",
    "it": "Capitolato.md",
}
# What a turn reads of the file, and how many stages a project may go through.
TEXT_CHARACTERS = 12_000
STAGES = 40
STAGE_CHARACTERS = 600

RULE = """This project is seen through to its end, over as many turns as it takes. Its reference is the file "{name}" of the project, which the person can read and change at any time.
It says, in the person's language: the goal; what is expected, at the level of the best comparable product, in terms of what the person can do; the decisions taken; what the person has not said and is still open, written as open and never as a fact; and the stages, one line each, as a task list:
- [ ] what the person can do once it is done: how someone who did not make it will see that it holds
Only the stages carry a box; everything else is written in plain lines. The first stage delivers the whole product, usable from one end to the other, however simple. Each later stage improves what disappoints most when it is used. A stage is never a technical part of the work. One stage is enough for something small only: plan those that reach what is expected.
Do one stage at a time, the first that is not ticked, and nothing of the later ones. Never tick a stage: it is ticked once someone who did not make it has tried it. When the person changes what they expect, change the file first, under the same name, and keep the lines of the stages already ticked as they are."""
MISSING = (
    "\nThe file does not exist yet: publish it first, then do its first stage in "
    "this same turn."
)
PRESENT = "\nThe file as it is now:\n\n{text}"
DUE = "\n\nThe stage due now: {stage}"

NEXT: dict[str, str] = {
    "en": "The stage before holds: someone who did not make it has tried it. Do this one, as the specification says, and keep everything that works:\n\n{words}\n\nTry it yourself, then publish the files under the same names.",
    "fr": "L’étape précédente tient : quelqu’un qui ne l’a pas faite l’a essayée. Fais celle-ci, comme le dit le cahier des charges, et garde tout ce qui marche :\n\n{words}\n\nEssaie-la toi-même, puis publie les fichiers sous les mêmes noms.",
    "de": "Die vorige Etappe hält: Jemand, der sie nicht gemacht hat, hat sie ausprobiert. Mach diese, wie es im Lastenheft steht, und behalte alles, was funktioniert:\n\n{words}\n\nProbiere sie selbst aus und veröffentliche dann die Dateien unter denselben Namen.",
    "es": "La etapa anterior se sostiene: alguien que no la hizo la ha probado. Haz esta, como dicen las especificaciones, y conserva todo lo que funciona:\n\n{words}\n\nPruébala tú mismo y publica los archivos con los mismos nombres.",
    "it": "La tappa precedente regge: chi non l’ha fatta l’ha provata. Fai questa, come dice il capitolato, e conserva tutto ciò che funziona:\n\n{words}\n\nProvala tu stesso, poi pubblica i file con gli stessi nomi.",
}


def split(line: str) -> tuple[str, str] | None:
    """(what comes before the box, the stage) of a line of a task list."""
    start = line.lstrip()
    if start[:1] not in {"-", "*", "+"}:
        return None
    box = start[1:].lstrip()
    stage = box[3:].strip()
    if box[:3].lower() not in {"[ ]", "[x]"} or box[3:4].strip() or not stage:
        return None
    return line[: len(line) - len(box)], stage[:STAGE_CHARACTERS]


def stages(text: str) -> list[str]:
    """The stages the file lists, in its order."""
    listed = [found[1] for line in text.splitlines() if (found := split(line))]
    return list(dict.fromkeys(listed))[:STAGES]


def due(text: str, held: Sequence[str]) -> tuple[str, str]:
    """(the stage due, the one after it); empty when there is none."""
    left = [stage for stage in stages(text) if stage not in held] + ["", ""]
    return left[0], left[1]


def ticked(text: str, held: Sequence[str]) -> str:
    """The file with a tick where a stage was tried and held, and nowhere else."""
    lines = []
    for line in text.splitlines(keepends=True):
        if found := split(line):
            before, stage = found
            mark = "[x]" if stage in held else "[ ]"
            line = before + mark + line[len(before) + 3 :]
        lines.append(line)
    return "".join(lines)


def find(files: ProjectFiles) -> tuple[dict[str, Any], str] | None:
    """(the file, its present text), or None: absent, unreadable or not for a model."""
    names = {name.casefold() for name in NAMES.values()}
    for file in files.listing("file"):
        name = str(file.get("relative_path") or "").rsplit("/", 1)[-1]
        if name.casefold() not in names or not file.get("version_id"):
            continue
        try:
            files.version(file["id"], model=True)
            return file, files.content(file["id"])[1].decode("utf-8")
        except (ProjectError, OSError, UnicodeDecodeError) as error:
            log.warning("project_reference_unread error=%s", type(error).__name__)
    return None


def reference(files: ProjectFiles) -> str:
    """What a turn of a project seen through is told, or nothing."""
    scope = files.scope
    row = scope.db.execute(
        "SELECT record->'leads'->>%s AS led, record->'held'->%s AS held, record->>'locale' AS locale "
        "FROM atlas_projects.supervisors WHERE org_id=%s AND member_id=%s AND enabled",
        (files.project, files.project, scope.identity.org, scope.identity.member),
    ).fetchone()
    if row is None or row["led"] != "true":
        return ""
    found = find(files)
    if found is None:
        name = NAMES.get(str(row["locale"]), NAMES["en"])
        return "\n\n" + RULE.format(name=name) + MISSING
    file, text = found
    stage, _ = due(text, row["held"] or [])
    return (
        "\n\n"
        + RULE.format(name=file["relative_path"])
        + PRESENT.format(text=text[:TEXT_CHARACTERS])
        + (DUE.format(stage=stage) if stage else "")
    )


def tick(files: ProjectFiles, held: Sequence[str]) -> None:
    """Write in the file which stages hold."""
    if (found := find(files)) is None:
        return
    file, text = found
    marked = ticked(text, held)
    if marked != text:
        files.overwrite(file, marked.encode())
