"""The form of a delivered file, checked by measure.

The exam is written from the person's messages alone (examiner.py), so a
defect of form nobody thought to forbid is not in it: a report asked without
a length came out on two nearly empty pages and every check was proven. A few
points of craft hold for any deliverable of its type. Code decides them, never
a model, from what the observation already measures when it opens, renders,
recalculates and runs each file (examiner_observe.py). Each has one measure
and one threshold, those of the check the product already had, which stands
aside while the examiner governs the turn (examiner_turn.governs):

- opens: the observation could not open the file, or a picture that does not
  decode (image_deliverables.inspect), or a web page that never loads;
- pages: a document or a PDF of upright pages takes more pages than its
  content fits on, with a page nearly empty (doc_render/form.py: spread);
- cut_text: text drawn outside its slide or page (form.py: Page.outside);
- formulas: a formula whose recomputed result is an error, unless the file
  itself holds a value for it (one engine may refuse what another reads: a
  sheet named by a number without quotes);
- empty_totals: a formula that adds up empty cells only
  (doc_render/references.py: formula_reads_only_empty_cells);
- picture: one flat colour over the whole picture (image_deliverables), or
  bytes of another format than its name says;
- app_error: an error raised when a page opens, or a page that stops
  responding (app_render.use). A page that asked for something outside itself
  says nothing here: the browser of the examination has no network, and what
  it lacks may be why the error came.

The person's request always wins. The exam writer is given these points
(examiner.FORM_POINTS) and names those the request makes irrelevant, each with
its reason (examiner.Exam.set_aside): a page break asked before each part, a
cover page, an empty template to fill in. No code reads the person's words for
it. A file that does not open is never set aside.

A measure that fails joins the exam as a check of its own origin (CraftCheck),
failed with the measured fact: it goes back to the writer for a repair like
any other failure, and it is not critical (only a file that does not open is).
One that holds, was set aside or could not be made adds no check: it is in the
stored result only (Result.craft). What could not be measured is no failure.
"""

from __future__ import annotations

from collections.abc import Sequence
import io
from pathlib import PurePosixPath
from typing import Any

from services.orchestrator.examiner import (
    FORM_POINTS,
    CraftCheck,
    Exam,
    Measure,
    Pages,
    Verdict,
)

OPENS = "opens"
PAGES = "pages"
CUT_TEXT = "cut_text"
FORMULAS = "formulas"
EMPTY_TOTALS = "empty_totals"
PICTURE = "picture"
APP_ERROR = "app_error"
# Named in one fact or one verdict, at most: cells, texts, errors, files.
NAMED = 5
NAMED_CHARACTERS = 80


def _named(items: Sequence[str]) -> str:
    shown = ", ".join(item[:NAMED_CHARACTERS] for item in items[:NAMED])
    more = len(items) - NAMED
    return shown + (f" and {more} more" if more > 0 else "")


def laid_out(name: str, pages: Pages, flows: bool) -> list[Measure]:
    """The measures of a file laid out as pages. flows: its content goes from
    one page to the next (a document), where each slide is its own."""
    from packages.doc_render import form

    unit = "page" if flows else "slide"
    found = [Measure(CUT_TEXT, name, _outside(pages, unit))]
    if flows and not pages.landscape and pages.total == len(pages.filled):
        found.append(Measure(PAGES, name, form.spread(pages.filled)))
    return found


def _outside(pages: Pages, unit: str) -> str:
    """Where text is drawn past an edge: each page with its first such text."""
    texts: dict[int, list[str]] = {}
    for number, text in pages.outside:
        texts.setdefault(number, []).append(text)
    if not texts:
        return ""
    return "text drawn outside the edges, where nobody sees it: " + _named(
        [
            f'{unit} {number}, {len(found)} line(s) from "{found[0][:40]}"'
            for number, found in texts.items()
        ]
    )


def workbook(name: str, content: bytes, computed: bytes | None) -> list[Measure]:
    """The measures of a workbook that holds formulas; computed is its copy
    recalculated by an office engine (None when it could not be made)."""
    import openpyxl

    from packages.doc_render import references

    formulas = openpyxl.load_workbook(io.BytesIO(content))
    stored = openpyxl.load_workbook(io.BytesIO(content), data_only=True)
    engine = (
        openpyxl.load_workbook(io.BytesIO(computed), data_only=True)
        if computed is not None
        else stored
    )
    errors: list[str] = []
    for sheet in formulas.worksheets:
        if sheet.title not in engine.sheetnames:
            continue
        for row in sheet.iter_rows():
            for cell in row:
                if cell.data_type != "f":
                    continue
                result = engine[sheet.title][cell.coordinate]
                kept = stored[sheet.title][cell.coordinate]
                if result.data_type == "e" and (
                    kept.value is None or kept.data_type == "e"
                ):
                    errors.append(f"{sheet.title}!{cell.coordinate} = {result.value}")
    empty = [
        f"{finding.sheet}!{finding.cell}"
        for finding in references.findings(content)
        if finding.code == references.EMPTY
    ]
    return [
        Measure(
            FORMULAS,
            name,
            f"{len(errors)} formula(s) in error: {_named(errors)}" if errors else "",
        ),
        Measure(
            EMPTY_TOTALS,
            name,
            f"{len(empty)} formula(s) read empty cells only: {_named(empty)}"
            if empty
            else "",
        ),
    ]


def pdf(name: str, content: bytes) -> list[Measure]:
    """The measures of a PDF, on the file itself."""
    from packages.doc_render import form

    measured = form.measure(content)
    outside = [(page.number, text) for page in measured.pages for text in page.outside]
    return laid_out(
        name,
        Pages(
            measured.count,
            filled=measured.filled(),
            landscape=measured.landscape,
            outside=tuple(outside),
        ),
        True,
    )


def picture(name: str, content: bytes) -> list[Measure]:
    from services.orchestrator import image_deliverables

    suffix = PurePosixPath(name).suffix.lower()
    try:
        facts = image_deliverables.inspect(content, suffix, name)
    except image_deliverables.WrongFormat as error:
        return [Measure(PICTURE, name, str(error))]
    except image_deliverables.ImageError as error:
        return [Measure(OPENS, name, str(error))]
    return [Measure(PICTURE, name, "; ".join(image_deliverables.certain_gaps(facts)))]


def page_opened(name: str, outcome: dict[str, Any]) -> list[Measure]:
    """The measures of a web page opened without any step (app_render.use)."""
    if outcome.get("error"):
        return (
            [Measure(APP_ERROR, name, "the page stops responding once it is open")]
            if outcome["error"] == "app_not_responding"
            else []
        )
    if outcome.get("blocked_requests"):
        return []
    errors = [
        str(error.get("message") or "")
        for error in outcome.get("page_errors") or []
        if isinstance(error, dict)
    ]
    if not outcome.get("loaded", True):
        return [Measure(OPENS, name, f"the page never loads: {_named(errors)}")]
    return [
        Measure(
            APP_ERROR,
            name,
            f"error(s) raised when the page opens: {_named(errors)}" if errors else "",
        )
    ]


def judged(
    measures: Sequence[Measure], exam: Exam, language: str
) -> tuple[list[CraftCheck], list[Verdict], list[dict[str, str]]]:
    """The checks the measures add to an exam, one for each point that fails
    on a file or more, with their verdicts; and what became of every measure,
    for the record."""
    from services.orchestrator.work_progress import PLAN_LABELS

    words = PLAN_LABELS.get(language, PLAN_LABELS["en"])
    failed: dict[str, list[Measure]] = {}
    record: list[dict[str, str]] = []
    for measure in measures:
        reason = exam.set_aside.get(measure.point)
        state = "holds" if not measure.fact else "failed"
        if measure.fact and measure.point in FORM_POINTS and reason is not None:
            state = "set_aside"
        if state == "failed":
            failed.setdefault(measure.point, []).append(measure)
        record.append(
            {
                "point": measure.point,
                "file": measure.file,
                "state": state,
                **({"fact": measure.fact} if measure.fact else {}),
                **({"reason": reason or ""} if state == "set_aside" else {}),
            }
        )
    checks = [
        CraftCheck(
            id="form-" + point,
            statement=words["craft_" + point].format(
                files=", ".join(item.file for item in items)
            ),
            kind="look",
            critical=point == OPENS,
            turn=max((check.turn for check in exam.checks), default=1),
        )
        for point, items in failed.items()
    ]
    verdicts = [
        Verdict(
            "form-" + point,
            "failed",
            "Measured: "
            + "; ".join(f"{item.file}: {item.fact}" for item in items[:NAMED]),
        )
        for point, items in failed.items()
    ]
    return checks, verdicts, record
