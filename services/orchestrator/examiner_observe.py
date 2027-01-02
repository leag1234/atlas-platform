"""The observation: what code sees in every delivered file, with no judgement.

The examiner's judge reads this text before anything else (examiner.py), so
it must be faithful and complete within stated bounds, and say what it left
out or could not do:

- a workbook: sheet order and names, every non-empty cell with its formula
  and the result an office engine recomputes for it (Instruments.recalculate:
  the Work container's engine, code_worker.recalculate), and the result stored
  in the file when it differs;
- a deck: each slide as it is (title, texts by level, tables, notes, pictures
  and charts counted). The slides are read one by one from the file: the
  read-back used for revisions (packages/doc_render/readback.py) joins a
  slide that continues the previous one, which a count of slides must not;
- a document: its paragraphs with their styles and its tables in reading
  order (each with its number of rows), and the number of pages when rendered
  (Instruments.pages: deliverable_render.render_pages) with, when the
  renderer measured it, the share of the last page's height that its text
  and pictures span (packages/doc_render/form.py: from the first to the last
  of them, the running footer left out);
- a PDF: its pages and their text;
- a web page: what it shows when opened in a browser without network, its
  fields, what it stores, its errors (Instruments.app: app_render.use);
- an image: format, size, ratio (image_deliverables.inspect) and main colours;
- a text or source file: its beginning (the judge reads the rest by parts:
  read_text); a code tree: the run of its tests (Instruments.tests);
- anything else: its size.

The same readings give the measures of form (examiner_craft.py,
Observation.measures): a deck is rendered for them, a PDF is measured as it
is. A measure that could not be made is no defect and is left out.

Bounds: CELLS non-empty cells per sheet, TEXT characters of running text per
file, FILE characters per file, TOTAL characters in all, FILES files; the
text says each time something was cut. An instrument that fails or exceeds
the time given is named in the text and in Observation.could_not_run.

The files the person provided to the work are read by the same readers, as
given data (provided, with_material): no instrument runs on them (a
workbook's results are the stored ones, a web page is its source), each is
cut at MATERIAL_TEXT characters, at most MATERIAL_FILES are shown, within
MATERIAL_TOTAL characters and what TOTAL leaves after the delivered files;
every cut and every file left out is said.

A web page the judge operates (describe_app) answers with what each step
changed since the step before it (step_changes: lines of the visible text
added, removed or changed, field values, stored keys), then the state after
the last step. The visible text of that state is shown up to STEP_TEXT
characters. It was 600: a list of fifteen lines already passed it, so the
judge could not see what its step had done and repeated steps until its
rounds were spent. STEP_TEXT is what the observation shows of the same page
when it opens (PAGE_TEXT): forty lines of sixty characters, a list and its
form. The changes are computed on all the text read (STEP_READ characters a
step, the bound the render worker already keeps for a page's last state), so
a line that changed past the cut is still named. The whole answer stays
within what an action returns to the judge (examiner.OUTPUT_CHARACTERS): the
changes of the steps keep CHANGES_ROOM characters of it, the text of the last
state giving way when the page is long, and every cut is said.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
import difflib
import io
import json
import math
from pathlib import PurePosixPath
import time
from typing import Any, cast

from services.orchestrator import examiner_craft
from services.orchestrator.examiner import (
    OUTPUT_CHARACTERS,
    Delivered,
    FileObservation,
    Instruments,
    Material,
    Observation,
    Pages,
    Measure,
    cause_of,
    received,
    refusals,
)

CELLS = 320
SCAN_CELLS = 400_000
TEXT = 9000
SOURCE = 5000
TABLE_ROWS = 25
PAGE_TEXT = 2500
FILE = 60_000
TOTAL = 120_000
FILES = 40
TEST_OUTPUT = 1800
# The visible text shown of a web page after the judge's last step, and what
# is read of it after each step to say what the step changed (the module's
# description).
STEP_TEXT = PAGE_TEXT
STEP_READ = 4000
# The tool scrolls to what a step uses; the person has to know that it is there.
OFF_SCREEN = " [it was out of the screen: scrolled to reach it]"
# What one step changed: lines named per kind of change, and of each line.
CHANGED_LINES = 12
CHANGED_LINE = 160
# The room the changes of the steps keep in an action's answer: the text of
# the last state gives way to them when the page is long.
CHANGES_ROOM = 1500
# Two lines are one line that changed when they are this much alike (the
# share of their characters they have in common, in order), looked for among
# at most this many pairs of lines.
ALIKE = 0.6
PAIRED_LINES = 2500
STEP_HEAD = 240
STATE_ITEMS = 400
CONTROLS_TOLD = 1600
# The files the person provided: how many are shown, of each, and in all.
MATERIAL_FILES = 5
MATERIAL_TEXT = 4000
MATERIAL_TOTAL = 16_000
# What the judge reads of a text file by an action: the room the head and the
# last line of the answer keep, and what is shown around a text it looks for
# in a line longer than that.
READ_ROOM = 400
FOUND_LINE = 400
STORED_TOLERANCE = 0.005
COLOURS = 6

KINDS = {
    ".xlsx": "workbook",
    ".xlsm": "workbook",
    ".pptx": "presentation",
    ".docx": "document",
    ".pdf": "pdf",
    ".html": "web_page",
    ".htm": "web_page",
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".webp": "image",
    ".gif": "image",
}


def kind_of(name: str) -> str:
    """What a delivered file is, by its suffix ("file" when not described)."""
    return KINDS.get(PurePosixPath(name).suffix.lower(), "file")


def format_of(name: str) -> str:
    return PurePosixPath(name).suffix.lower() or "none"


class _Missing:
    """What could not be done while observing, shared by the files."""

    def __init__(self, deadline: float) -> None:
        self.deadline = deadline
        self.codes: list[str] = []
        self.measures: list[Measure] = []

    def left(self) -> float:
        return self.deadline - time.monotonic()

    def note(self, what: str, error: BaseException) -> str:
        cause = cause_of(error)
        self.codes.append(f"{what}:{cause}")
        return cause


# ---- workbook ------------------------------------------------------------------


def _formula(value: Any) -> str | None:
    text = getattr(value, "text", None)  # an array formula
    if isinstance(text, str):
        return text if text.startswith("=") else "=" + text
    if isinstance(value, str) and value.startswith("="):
        return value
    return None


def _same(stored: Any, computed: Any) -> bool:
    if stored == computed:
        return True
    numbers = (int, float)
    return (
        isinstance(stored, numbers)
        and isinstance(computed, numbers)
        and not isinstance(stored, bool)
        and not isinstance(computed, bool)
        and math.isclose(stored, computed, rel_tol=1e-9, abs_tol=STORED_TOLERANCE)
    )


def has_formulas(content: bytes) -> bool:
    import openpyxl

    book = openpyxl.load_workbook(io.BytesIO(content))
    scanned = 0
    for sheet in book.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                scanned += 1
                if scanned > SCAN_CELLS:
                    return True
                if _formula(cell.value) is not None:
                    return True
    return False


def workbook_text(
    name: str, content: bytes, computed: bytes | None, note: str
) -> tuple[str, bool]:
    """Every non-empty cell of every sheet; a formula with the result the
    engine computed (computed: the recalculated workbook, None when it could
    not be made) and the stored one when it differs."""
    import openpyxl

    formulas = openpyxl.load_workbook(io.BytesIO(content))
    stored = openpyxl.load_workbook(io.BytesIO(content), data_only=True)
    engine = (
        openpyxl.load_workbook(io.BytesIO(computed), data_only=True)
        if computed is not None
        else None
    )
    cut = False
    lines = [
        f"WORKBOOK {name}: {len(formulas.sheetnames)} sheet(s), in order: "
        f"{formulas.sheetnames}; {note}"
    ]
    for sheet in formulas.worksheets:
        lines.append(
            f"--- sheet {sheet.title!r}: {sheet.max_row} rows x "
            f"{sheet.max_column} columns"
        )
        kept = stored[sheet.title]
        recomputed = (
            engine[sheet.title]
            if engine is not None and sheet.title in engine.sheetnames
            else None
        )
        shown = 0
        for row in sheet.iter_rows():
            for cell in row:
                if cell.value is None:
                    continue
                shown += 1
                if shown > CELLS:
                    continue
                formula = _formula(cell.value)
                if formula is None:
                    lines.append(f"{cell.coordinate}: {cell.value!r}")
                    continue
                in_file = kept[cell.coordinate].value
                if recomputed is None:
                    lines.append(
                        f"{cell.coordinate}: {formula}   => {in_file!r} "
                        "(result stored in the file, not recomputed)"
                    )
                    continue
                value = recomputed[cell.coordinate].value
                extra = (
                    ""
                    if _same(in_file, value)
                    else f"   [stored result in the file: {in_file!r}]"
                )
                lines.append(f"{cell.coordinate}: {formula}   => {value!r}{extra}")
        if shown > CELLS:
            cut = True
            lines.append(f"... {shown - CELLS} more non-empty cells not shown")
    return "\n".join(lines), cut


async def _workbook(
    file: Delivered, instruments: Instruments, missing: _Missing
) -> tuple[str, bool]:
    computed: bytes | None = None
    if not await asyncio.to_thread(has_formulas, file.content):
        note = "it holds no formula"
    else:
        try:
            seconds = missing.left()
            if seconds <= 1:
                raise TimeoutError
            async with asyncio.timeout(seconds):
                computed = await instruments.recalculate(
                    file.name, file.content, seconds
                )
            note = (
                "formula results below are recomputed by an office engine "
                "from the typed cells"
            )
        except Exception as error:  # noqa: BLE001 - said in the observation
            cause = missing.note("recalculate", error)
            note = f"recompute unavailable ({cause}); stored results shown"
        await _measured(
            missing, examiner_craft.workbook, file.name, file.content, computed
        )
    return await asyncio.to_thread(
        workbook_text, file.name, file.content, computed, note
    )


async def _measured(
    missing: _Missing, measure: Callable[..., list[Measure]], *given: Any
) -> None:
    """Add what one measure of form finds; one that fails measures nothing."""
    try:
        missing.measures.extend(await asyncio.to_thread(measure, *given))
    except Exception as error:  # noqa: BLE001 - unmeasured is no defect
        missing.note("form", error)


def describe_what_if(name: str, outcome: dict[str, Any]) -> str:
    """A what-if's result as text (code_worker.use_spreadsheet's result)."""

    def shown(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, default=str)

    lines = [
        f"WHAT-IF on a copy of {name} (the delivered file is unchanged), "
        "recalculated by an office engine"
    ]
    for edit in outcome.get("edits") or []:
        lines.append(
            f"set {edit.get('cell')}: {shown(edit.get('before'))} -> "
            f"{shown(edit.get('after'))}"
        )
    if "changed" in outcome:
        changed = outcome.get("changed") or []
        total = outcome.get("changed_count", len(changed))
        lines.append(
            f"formula results that changed: {total}; that did not change: "
            f"{outcome.get('unchanged_count', 0)}"
        )
        for item in changed:
            lines.append(
                f"   {item.get('cell')}: {shown(item.get('before'))} -> "
                f"{shown(item.get('after'))}"
            )
        if isinstance(total, int) and total > len(changed):
            lines.append(f"   ... {total - len(changed)} more not shown")
    read = outcome.get("read") or {}
    before = outcome.get("read_before") or {}
    if read:
        lines.append("cells read" + (" (after the change)" if before else "") + ":")
        for cell, value in read.items():
            earlier = f"   (before: {shown(before[cell])})" if cell in before else ""
            lines.append(f"   {cell} = {shown(value)}{earlier}")
        if outcome.get("read_truncated"):
            lines.append("   ... more cells not shown")
    errors = outcome.get("formula_errors") or []
    if errors:
        lines.append(
            "formula errors: "
            + ", ".join(f"{e.get('cell')} = {e.get('value')}" for e in errors[:40])
        )
    return "\n".join(lines)


# ---- presentation, document, PDF -----------------------------------------------


def _shapes(container: Any) -> Iterator[Any]:
    """The shapes of a slide, those inside groups included."""
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    for shape in container:
        if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
            yield from _shapes(shape.shapes)
        else:
            yield shape


def presentation_text(name: str, content: bytes) -> tuple[str, bool]:
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    deck = Presentation(io.BytesIO(content))
    lines = [f"PRESENTATION {name}: {len(deck.slides)} slide(s)"]
    size = 0
    cut = False
    for index, slide in enumerate(deck.slides, 1):
        heading = slide.shapes.title
        title = (
            heading.text_frame.text.strip()
            if heading is not None and heading.has_text_frame
            else None
        )
        shapes = list(_shapes(slide.shapes))
        pictures = sum(1 for s in shapes if s.shape_type == MSO_SHAPE_TYPE.PICTURE)
        charts = sum(1 for s in shapes if getattr(s, "has_chart", False))
        lines.append(
            f"--- slide {index}: title {title!r}; {pictures} picture(s)"
            + (f"; {charts} chart(s)" if charts else "")
            + ("; hidden" if slide._element.get("show") == "0" else "")
        )
        if cut:
            continue
        for shape in shapes:
            own_title = heading is not None and shape.shape_id == heading.shape_id
            if shape.has_text_frame and not own_title:
                for paragraph in shape.text_frame.paragraphs:
                    text = "".join(run.text for run in paragraph.runs).strip()
                    if text:
                        size += len(text)
                        lines.append(f"   {'  ' * paragraph.level}- {text}")
            if getattr(shape, "has_table", False):
                for row in shape.table.rows:
                    text = " | ".join(cell.text.strip() for cell in row.cells)
                    size += len(text)
                    lines.append("   | " + text)
        if slide.has_notes_slide:
            frame = slide.notes_slide.notes_text_frame
            notes = frame.text.strip() if frame is not None else ""
            if notes:
                lines.append(f"   notes: {notes[:300]}")
        if size > TEXT * 2:
            cut = True
            lines.append("... (the text of the following slides is not shown)")
    return "\n".join(lines), cut


def document_text(name: str, content: bytes, pages: str) -> tuple[str, bool]:
    from docx import Document
    from docx.table import Table

    document = Document(io.BytesIO(content))
    lines = [
        f"DOCUMENT {name}: {pages}; {len(document.tables)} table(s); "
        f"{len(document.inline_shapes)} inline picture(s)"
    ]
    shown = 0
    tables = 0
    cut = False
    for block in document.iter_inner_content():
        if isinstance(block, Table):
            tables += 1
            lines.append(f"--- table {tables}: {len(block.rows)} row(s)")
            for row in block.rows[:TABLE_ROWS]:
                lines.append("   | " + " | ".join(c.text.strip() for c in row.cells))
            if len(block.rows) > TABLE_ROWS:
                cut = True
                lines.append(f"   ... {len(block.rows) - TABLE_ROWS} more rows")
            continue
        text = block.text.strip()
        if not text:
            continue
        shown += len(text)
        if shown > TEXT:
            cut = True
            lines.append("... (rest of the text not shown)")
            break
        style = block.style.name if block.style is not None else ""
        lines.append(f"[{style}] {text}")
    return "\n".join(lines), cut


async def _laid_out(
    file: Delivered, instruments: Instruments, missing: _Missing, flows: bool
) -> Pages:
    """A file laid out as pages within the time left, its form measured."""
    seconds = missing.left()
    if seconds <= 1:
        raise TimeoutError
    async with asyncio.timeout(seconds):
        pages = await instruments.pages(file.name, file.content, seconds)
    await _measured(missing, examiner_craft.laid_out, file.name, pages, flows)
    return pages


async def _presentation(
    file: Delivered, instruments: Instruments, missing: _Missing
) -> tuple[str, bool]:
    described = await asyncio.to_thread(presentation_text, file.name, file.content)
    try:
        await _laid_out(file, instruments, missing, False)
    except Exception as error:  # noqa: BLE001 - its form stays unmeasured
        missing.note("pages", error)
    return described


async def _document(
    file: Delivered, instruments: Instruments, missing: _Missing
) -> tuple[str, bool]:
    try:
        laid_out = await _laid_out(file, instruments, missing, True)
        pages = f"{laid_out.total} page(s) when rendered"
        if 0 < laid_out.total == len(laid_out.filled):
            # A measure, with no word on what it means for the request.
            pages += (
                f", the text and pictures of page {laid_out.total} spanning "
                f"{round(100 * laid_out.filled[-1])} % of its height"
            )
    except Exception as error:  # noqa: BLE001 - said in the observation
        pages = f"page count not available ({missing.note('pages', error)})"
    return await asyncio.to_thread(document_text, file.name, file.content, pages)


def pdf_text(name: str, content: bytes) -> tuple[str, bool]:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(content))
    lines = [f"PDF {name}: {len(reader.pages)} page(s)"]
    shown = 0
    cut = False
    for number, page in enumerate(reader.pages, 1):
        try:
            text = " ".join((page.extract_text() or "").split())
        except Exception:  # noqa: BLE001 - a page without readable text
            text = ""
        shown += len(text[:PAGE_TEXT])
        if shown > TEXT:
            cut = True
            lines.append("... (the text of the following pages is not shown)")
            break
        lines.append(
            f"--- page {number}: {text[:PAGE_TEXT]}"
            + (" ... (page text cut)" if len(text) > PAGE_TEXT else "")
        )
    return "\n".join(lines), cut


# ---- web page ------------------------------------------------------------------


def _control_line(control: dict[str, Any]) -> str:
    """One control, or several alike, in the words a step can copy."""
    target = str(control.get("target"))
    places = control.get("places") or []
    named = [item for item in control.get("named") or [] if len(item) == 2]
    if not places:
        label = json.dumps(named[0][1], ensure_ascii=False) if named else ""
        return f"{target} {label}".strip()
    head = f"{target}:visible >> nth="
    count = int(control.get("count") or 1)
    if len(named) == count:
        return ", ".join(
            f"{head if index == 0 else 'nth='}{place} "
            + json.dumps(label, ensure_ascii=False)
            for index, (place, label) in enumerate(named)
        )
    line = f"{head}{places[0]}"
    if count > 1:
        line += f" to nth={places[-1]} ({count}"
        line += f", {control['laid_out']})" if control.get("laid_out") else ")"
    if named:
        line += f", such as nth={named[0][0]} " + json.dumps(
            named[0][1], ensure_ascii=False
        )
    return line


def control_lines(state: dict[str, Any], indent: str) -> list[str]:
    """What can be pressed on the page and the target that names it."""
    told = [
        _control_line(control)
        for control in state.get("controls") or []
        if isinstance(control, dict)
    ]
    if not told:
        return []
    listed = "; ".join(told)
    return [
        f"{indent}controls (targets to copy into a step): {listed[:CONTROLS_TOLD]}"
        + (" ... (cut)" if len(listed) > CONTROLS_TOLD else "")
    ]


def _state_lines(state: Any, indent: str, text_limit: int) -> list[str]:
    if not isinstance(state, dict):
        return []
    if state.get("error"):
        return [f"{indent}state unreadable: {str(state['error'])[:160]}"]
    lines = []
    text = str(state.get("text") or "")
    cut = ""
    if len(text) > text_limit:
        cut = (
            f" ... (cut: {len(text) - text_limit} more characters read on the "
            "page are not shown)"
        )
    elif len(text) >= STEP_READ:
        cut = (
            f" ... (cut: the page holds more text than the {STEP_READ} characters read)"
        )
    lines.append(f"{indent}visible text: {text[:text_limit]}{cut}")
    fields = state.get("fields") or []
    if fields:
        listed = "; ".join(
            f"{field.get('name')} = {json.dumps(field.get('value'), ensure_ascii=False)}"
            for field in fields
            if isinstance(field, dict)
        )
        lines.append(
            f"{indent}fields ({len(fields)}): {listed[: STATE_ITEMS * 2]}"
            + (" ... (cut)" if len(listed) > STATE_ITEMS * 2 else "")
        )
    lines.extend(control_lines(state, indent))
    storage = state.get("storage")
    if isinstance(storage, dict) and any(storage.values()):
        stored = json.dumps(storage, ensure_ascii=False)
        lines.append(
            f"{indent}stored data: {stored[: STATE_ITEMS * 2]}"
            + (" ... (cut)" if len(stored) > STATE_ITEMS * 2 else "")
        )
    return lines


def _clip(text: object, limit: int = CHANGED_LINE) -> str:
    value = " ".join(str(text).split())
    return value if len(value) <= limit else value[:limit] + "... (cut)"


def _lines(state: Any) -> list[str]:
    """The non-empty lines of the visible text of a page state."""
    text = str(state.get("text") or "") if isinstance(state, dict) else ""
    return [line.strip() for line in text.splitlines() if line.strip()]


def _asked(dialog: dict[str, Any]) -> str:
    """What the page asked, and what it was answered."""
    answer = dialog.get("answer")
    return str(dialog.get("message")) + (f" ({answer})" if answer else "")


def _named(found: list[str], indent: str, mark: str) -> list[str]:
    shown = [f"{indent}  {mark} {line}" for line in found[:CHANGED_LINES]]
    if len(found) > CHANGED_LINES:
        shown.append(f"{indent}  ... {len(found) - CHANGED_LINES} more not shown")
    return shown


def _paired(
    gone: list[str], come: list[str]
) -> tuple[list[tuple[str, str]], list[str], list[str]]:
    """Lines replaced by others, read as a person would: as many lines for as
    many are each one line that changed; otherwise each new line is the
    changed form of the old line it most resembles, when they are alike, and
    what is left was only removed or only added."""
    if not gone or not come:
        return [], gone, come
    if len(gone) == len(come):
        return list(zip(gone, come)), [], []
    if len(gone) * len(come) > PAIRED_LINES:
        return [], gone, come
    left = list(gone)
    pairs: list[tuple[str, str]] = []
    added: list[str] = []
    for now in come:
        best, score = -1, ALIKE
        for index, was in enumerate(left):
            ratio = difflib.SequenceMatcher(None, was, now, autojunk=False).ratio()
            if ratio > score:
                best, score = index, ratio
        if best < 0:
            added.append(now)
        else:
            pairs.append((left.pop(best), now))
    return pairs, left, added


def _field_values(state: dict[str, Any]) -> dict[str, Any]:
    """The values by name. Fields that share a name are told apart by their
    place: read as one, each step seemed to change them all."""
    values: dict[str, Any] = {}
    seen: dict[str, int] = {}
    for field in state.get("fields") or []:
        if not isinstance(field, dict):
            continue
        name = str(field.get("name"))
        seen[name] = seen.get(name, 0) + 1
        values[name if seen[name] == 1 else f"{name} ({seen[name]})"] = field.get(
            "value"
        )
    return values


def step_changes(before: Any, after: Any, indent: str = "   ") -> list[str]:
    """What a step changed on a page, from its state before and after: the
    lines of the visible text that were added, removed or changed, the field
    values and the stored keys that changed. Empty when nothing did."""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return []
    lines: list[str] = []
    old, new = _lines(before), _lines(after)
    added: list[str] = []
    removed: list[str] = []
    changed: list[str] = []
    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    for tag, first, last, start, stop in matcher.get_opcodes():
        if tag == "equal":
            continue
        pairs, gone, come = _paired(old[first:last], new[start:stop])
        changed.extend(f"{_clip(was)} -> {_clip(now)}" for was, now in pairs)
        removed.extend(_clip(line) for line in gone)
        added.extend(_clip(line) for line in come)
    if added or removed or changed:
        lines.append(
            f"{indent}visible text: {len(added)} line(s) added, {len(removed)} "
            f"removed, {len(changed)} changed"
        )
        lines.extend(_named(added, indent, "+"))
        lines.extend(_named(removed, indent, "-"))
        lines.extend(_named(changed, indent, "~"))
        cut = max(len(str(state.get("text") or "")) for state in (before, after))
        if cut >= STEP_READ:
            lines.append(
                f"{indent}  (the text is read up to {STEP_READ} characters: a "
                "line may show as added or removed only because it crossed "
                "that limit)"
            )
    was_fields = _field_values(before)
    fields: list[str] = []
    for key, value in _field_values(after).items():
        if was_fields.get(key) == value:
            continue
        was = _clip(json.dumps(was_fields.get(key), ensure_ascii=False), 80)
        now = _clip(json.dumps(value, ensure_ascii=False), 80)
        fields.append(f"{key}: {was} -> {now}")
    if fields:
        lines.append(f"{indent}fields changed: " + "; ".join(fields[:CHANGED_LINES]))
    stored: list[str] = []
    was_stored, now_stored = before.get("storage"), after.get("storage")
    areas = sorted(
        {
            *(was_stored if isinstance(was_stored, dict) else {}),
            *(now_stored if isinstance(now_stored, dict) else {}),
        }
    )
    for area in areas:
        earlier = was_stored.get(area) if isinstance(was_stored, dict) else None
        later = now_stored.get(area) if isinstance(now_stored, dict) else None
        earlier = earlier if isinstance(earlier, dict) else {}
        later = later if isinstance(later, dict) else {}
        for key in sorted({*earlier, *later}):
            if key not in earlier:
                stored.append(f"{area} + {key} = {_clip(later[key], 80)}")
            elif key not in later:
                stored.append(f"{area} - {key}")
            elif earlier[key] != later[key]:
                stored.append(f"{area} ~ {key} = {_clip(later[key], 80)}")
    if stored:
        lines.append(
            f"{indent}stored keys changed (+ added, - removed, ~ new value): "
            + "; ".join(stored[:CHANGED_LINES])
            + (
                f"; ... {len(stored) - CHANGED_LINES} more"
                if len(stored) > CHANGED_LINES
                else ""
            )
        )
    return lines


# Files the page gave whose text is shown.
GIVEN_SHOWN = 2

# What a step that changed no text, field, control or stored data is told as.
NOTHING_CHANGED = "   nothing changed on the page or in its stored data"
DRAWN = dict(
    changed="   only what is drawn changed (a picture, a canvas, the place of things)",
    moves="   nothing changed in the text or the stored data; the drawing moves by itself",
)


def describe_app(
    name: str,
    outcome: dict[str, Any],
    opened_only: bool = False,
    asked: Sequence[dict[str, Any]] = (),
    limit: int = OUTPUT_CHARACTERS,
) -> str:
    """What a web page showed in the browser (app_render.use's result). For
    the observation (opened_only): the page as it opened. For steps the judge
    asked (asked: the steps as they were asked, for the value each one set):
    what each step did and changed since the step before it, then the state
    after the last one, the whole within limit characters (the changes take
    the room the last state leaves, and say when they are cut)."""
    steps = [step for step in outcome.get("steps") or [] if isinstance(step, dict)]
    first = steps[0] if steps else {}
    state = first.get("state") if isinstance(first.get("state"), dict) else {}
    title = state.get("title") if isinstance(state, dict) else ""
    head = (
        (f"BROWSER OBSERVATION of {name}" if opened_only else f"APP {name}")
        + f": opened without network, title {title!r}"
        + ("" if outcome.get("loaded", True) else "; THE PAGE DID NOT LOAD")
    )
    errors = [str(e.get("message"))[:160] for e in outcome.get("page_errors") or []]
    tail = (
        f"page errors: {errors[:5]}; blocked requests: "
        f"{(outcome.get('blocked_requests') or [])[:5]}; dialogs: "
        f"{[_asked(d) for d in outcome.get('dialogs') or []][:5]}"
    )
    if isinstance(disk := outcome.get("opened_by_double_click"), dict):
        tail += (
            f"; {disk.get('finding')} Refused by the browser: "
            f"{[str(e)[:160] for e in disk.get('errors') or []][:3]}"
        )
    given = [
        f"{file.get('name')} ({file.get('size_bytes', file.get('error'))} bytes, "
        f"step {file.get('step')})"
        for file in outcome.get("downloads") or []
        if isinstance(file, dict)
    ]
    if given:
        tail += f"; files given to download: {given[:5]}"
    # The last one of each name, as the person would open it.
    said = {
        str(file.get("name")): str(file["text"])
        for file in outcome.get("downloads") or []
        if isinstance(file, dict) and isinstance(file.get("text"), str)
    }
    if len(tail) > STATE_ITEMS * 2:
        tail = tail[: STATE_ITEMS * 2] + " ... (cut)"
    for file_name, text in list(said.items())[-GIVEN_SHOWN:]:
        tail += f"\nWHAT {file_name} SAYS:\n{text}"
    if opened_only or len(steps) <= 1:
        return "\n".join(
            [
                head,
                *_state_lines(state, "   ", PAGE_TEXT if opened_only else STEP_TEXT),
                tail,
            ]
        )
    told = (
        "   (each step: what it did, then what it changed since the step before "
        "it; the state after the last step follows)"
    )

    def last_state(text: int) -> list[str]:
        return [
            f"state after step {steps[-1].get('step')} (the last one):",
            *_state_lines(steps[-1].get("state"), "   ", text),
        ]

    def length(lines: Sequence[str]) -> int:
        return sum(len(line) + 1 for line in lines)

    # The room the changes of the steps have: what the last state and a line
    # that says steps are not described leave of the answer.
    fixed = length((head, told, tail)) + 240
    final = last_state(STEP_TEXT)
    room = limit - fixed - length(final)
    if room < CHANGES_ROOM:
        # The changes come first: the last state leaves them room, and says
        # how much of its text it then does not show.
        final = last_state(max(CHANGES_ROOM // 2, STEP_TEXT - (CHANGES_ROOM - room)))
        room = limit - fixed - length(final)
    lead: list[str] = []
    previous: Any = state
    described = 0
    for position, step in enumerate(steps[1:]):
        action = str(step.get("action"))
        if step.get("target"):
            action += f" {step['target']!r}"
        value = asked[position].get("value") if position < len(asked) else None
        if value is not None:
            action += f" = {json.dumps(value, ensure_ascii=False)}"
        times = asked[position].get("times") if position < len(asked) else None
        if isinstance(times, int) and times > 1:
            action += f" ({times} times)"
        named = json.dumps(step.get("named"), ensure_ascii=False)
        found = str(step.get("found_by") or "")
        if found and step.get("named"):
            found += f": {named}"
        result = (
            "ok" + (f" (found by {found})" if found else "")
            if step.get("ok")
            else "NOT DONE: " + str(step.get("error") or "failed")[:200]
        )
        if step.get("off_screen"):
            result += OFF_SCREEN
        if (shown := step.get("field_shows")) is not None:
            result += f"; ONCE TYPED, the field shows {shown!r}"
        block = [f"step {step.get('step')}: {_clip(action, STEP_HEAD)}: {result}"]
        now = step.get("state")
        readable = isinstance(now, dict) and not now.get("error")
        if not readable:
            cause = now.get("error") if isinstance(now, dict) else "no state"
            if step.get("ok") or now is not None:
                block.append(f"   state unreadable: {str(cause)[:160]}")
        else:
            block.extend(step_changes(previous, now))
            if isinstance(now, dict):
                block.extend(control_lines(now, "   new "))
                if now.get("looks_changed"):
                    block.append(
                        "   look changed: "
                        + _clip("; ".join(map(str, now["looks_changed"])), STATE_ITEMS)
                    )
            if len(block) == 1:
                how = now.get("drawn") if isinstance(now, dict) else None
                block.append(DRAWN.get(str(how), NOTHING_CHANGED))
            sound = now.get("sound") if isinstance(now, dict) else None
            if isinstance(sound, dict):
                block.append(
                    "   sound played since the step before: peak "
                    f"{sound.get('peak')} (0 is silence, over 1 is distorted)"
                )
        if step.get("page_errors"):
            block.append(f"   page errors: {step['page_errors']}"[:STATE_ITEMS])
        size = length(block)
        if size > room:
            # The step is still named, with as many of its changes as fit.
            kept = [block[0]]
            used = len(block[0]) + 1
            for line in block[1:]:
                if used + len(line) + 1 > room - 80:
                    break
                kept.append(line)
                used += len(line) + 1
            if used <= room:
                kept.append("   ... (what this step changed is cut here)")
                lead.extend(kept)
                described += 1
            break
        lead.extend(block)
        room -= size
        described += 1
        if readable:
            # The next step is compared with the last state that was read.
            previous = now
    left = len(steps) - 1 - described
    if left > 0:
        lead.append(
            f"... {left} more step(s) ran and are not described: the answer "
            "has no more room (send fewer steps in one action to read each one)"
        )
    return "\n".join([head, told, *lead, *final, tail])


async def _web_page(
    file: Delivered, instruments: Instruments, missing: _Missing
) -> tuple[str, bool]:
    head = f"WEB PAGE {file.name}: {len(file.content)} bytes"
    try:
        seconds = missing.left()
        if seconds <= 1:
            raise TimeoutError
        async with asyncio.timeout(seconds):
            outcome = await instruments.app(file.name, file.content, [], seconds)
    except Exception as error:  # noqa: BLE001 - said in the observation
        cause = missing.note("app", error)
        return f"{head}; it could not be opened in a browser here ({cause})", False
    await _measured(missing, examiner_craft.page_opened, file.name, outcome)
    if outcome.get("error"):
        cause = str(outcome["error"])[:60]
        missing.codes.append(
            "app:" + ("unavailable" if outcome.get("unavailable") else "error")
        )
        return f"{head}; it could not be opened in a browser here ({cause})", False
    return head + "\n" + describe_app(file.name, outcome, opened_only=True), False


# ---- image, text ---------------------------------------------------------------


def image_text(name: str, content: bytes) -> tuple[str, bool]:
    from PIL import Image

    from services.orchestrator import image_deliverables

    suffix = PurePosixPath(name).suffix.lower()
    try:
        facts = image_deliverables.inspect(content, suffix, name)
    except image_deliverables.ImageError as error:
        return f"IMAGE {name}: {error}", False
    measured = facts.measured()
    with Image.open(io.BytesIO(content)) as picture:
        # Sampled, never blended: every colour listed is one the image holds.
        small = (
            picture.convert("RGB")
            .resize((64, 64), Image.Resampling.NEAREST)
            .quantize(COLOURS)
            .convert("RGB")
        )
    counted = cast(
        "list[tuple[int, tuple[int, int, int]]]", small.getcolors(64 * 64) or []
    )
    colours = sorted(counted, reverse=True)
    palette = ", ".join(
        f"#{red:02x}{green:02x}{blue:02x} {100 * count // 4096}%"
        for count, (red, green, blue) in colours
    )
    return (
        f"IMAGE {name}: {facts.format}, {facts.width} x {facts.height} pixels "
        f"(width:height {facts.width / facts.height:.3f}, about "
        f"{measured['aspect_ratio']}; {measured['orientation']})"
        + (f"; {facts.frames} frames" if facts.frames > 1 else "")
        + ("; one single colour over the whole image" if facts.flat else "")
        + f"; main colours: {palette}. Use a look to see its content."
    ), False


def _body(content: bytes) -> str:
    """The text of a file, "" when it is not a text file."""
    try:
        body = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return ""
    return "" if "\x00" in body else body


def plain_text(name: str, content: bytes, readable: bool = False) -> tuple[str, bool]:
    """The beginning of a text file. readable: the judge can read the rest by
    an action (a delivered file), and the note of the cut says so."""
    body = _body(content)
    if not body:
        return f"FILE {name}: {len(content)} bytes (format not described)", False
    cut = len(body) > SOURCE
    lines = body.count("\n") + 1
    note = "\n... (truncated)"
    if readable:
        note = (
            f"\n... (cut in line {body[:SOURCE].count(chr(10)) + 1} of {lines}: the "
            "rest of this file is not shown here and can be read with the "
            '"read" action)'
        )
    return (
        f"TEXT FILE {name}: {len(body)} characters, {lines} lines\n"
        + body[:SOURCE]
        + (note if cut else "")
    ), cut


def unread_text(files: Sequence[Delivered], observation: Observation) -> bool:
    """Whether a delivered text file is not shown whole by the observation
    (cut, or left out of it): something is left to read (read_text)."""
    whole = {item.name for item in observation.files if not item.cut}
    return any(
        kind_of(file.name) == "file" and file.name not in whole for file in files
    )


def read_text(
    name: str,
    content: bytes,
    first: int | None = None,
    last: int | None = None,
    find: str | None = None,
    limit: int = OUTPUT_CHARACTERS,
) -> str:
    """A part of a delivered text file with its line numbers, within limit
    characters: the lines first to last, or the lines where the exact text
    find stands. What is left out is said."""
    body = _body(content)
    if not body:
        return f"[{name} is not a text file: read cannot show it]"
    lines = body.split("\n")
    total = len(lines)
    room = limit - READ_ROOM - len(name)
    shown: list[str] = []
    if find is not None:
        numbers: list[int] = []
        number, line_start, position = 1, 0, body.find(find)
        while position >= 0:
            number += body.count("\n", line_start, position)
            line_start = body.rfind("\n", 0, position) + 1
            if not numbers or numbers[-1] != number:
                numbers.append(number)
                line = lines[number - 1].rstrip("\r")
                if len(line) > FOUND_LINE:
                    # A long line is shown around the text found in it.
                    start = max(0, position - line_start - FOUND_LINE // 2)
                    line = (
                        f"(from character {start + 1} of {len(line)}) "
                        + line[start : start + FOUND_LINE]
                    )
                line = f"{number}: {line}"
                if len(line) + 1 <= room:
                    room -= len(line) + 1
                    shown.append(line)
                else:
                    room = 0
            position = body.find(find, position + len(find))
        head = (
            f"READ {name} ({total} lines): the text is in {len(numbers)} line(s)"
            if numbers
            else f"READ {name} ({total} lines): this exact text is nowhere in the file"
        )
        left = len(numbers) - len(shown)
        return "\n".join(
            [head, *shown, *([f"... {left} more line(s) not shown"] if left else [])]
        )
    start = first or 1
    if start > total:
        return f"[{name} has {total} lines: there is no line {start}]"
    stop = min(last or total, total)
    if stop < start:
        return '[read "to" comes before "from"]'
    at = start
    for line in lines[start - 1 : stop]:
        line = f"{at}: " + line.rstrip("\r")
        if len(line) + 1 > room:
            if not shown:
                # One line longer than the whole answer: its beginning.
                shown.append(
                    line[:room]
                    + f" ... (cut: {len(line) - room} more characters in this line)"
                )
                at += 1
            break
        room -= len(line) + 1
        shown.append(line)
        at += 1
    end = at - 1
    rest = (
        f"... lines {end + 1} to {total} are not shown here"
        if end < total
        else "(end of the file)"
    )
    return "\n".join([f"READ {name}: lines {start} to {end} of {total}", *shown, rest])


# ---- the material the person provided -------------------------------------------


def provided_text(name: str, content: bytes) -> tuple[str, bool]:
    """One provided file as text, by the readers of a delivered file and
    without any instrument: a workbook's formulas with the results stored in
    the file, a document without its page count, a web page as its source."""
    kind = kind_of(name)
    if kind == "workbook":
        return workbook_text(
            name, content, None, "results are those stored in the file"
        )
    if kind == "presentation":
        return presentation_text(name, content)
    if kind == "document":
        return document_text(name, content, "pages not counted")
    if kind == "pdf":
        return pdf_text(name, content)
    if kind == "image":
        return image_text(name, content)
    return plain_text(name, content)


async def provided(name: str, content: bytes) -> FileObservation:
    """A provided file as the judge is shown it: its text up to MATERIAL_TEXT
    characters, the cut said; a file that cannot be read says so. Never
    raises."""
    try:
        text, cut = await asyncio.to_thread(provided_text, name, content)
    except Exception as error:  # noqa: BLE001 - said in the observation
        return unread(name, type(error).__name__)
    if len(text) > MATERIAL_TEXT:
        text = (
            text[:MATERIAL_TEXT]
            + f"\n... (cut: {len(text) - MATERIAL_TEXT} more characters of this "
            "provided file are not shown)"
        )
        cut = True
    return FileObservation(name, "provided", text, cut=cut)


def unread(name: str, cause: str) -> FileObservation:
    """A provided file that could not be read, said as such."""
    return FileObservation(
        name,
        "provided",
        f"PROVIDED FILE {name}: could not be read here ({cause}); what depends "
        "on it cannot be established",
        unreadable=True,
    )


def with_material(observation: Observation, material: Material) -> None:
    """Put the provided files in an observation, within MATERIAL_TOTAL
    characters and what TOTAL leaves after the delivered files: a file that
    does not fit whole is cut and says so, one that has no room at all is
    named with those left out."""
    room = min(
        MATERIAL_TOTAL, TOTAL - sum(len(item.text) for item in observation.files)
    )
    shown: list[FileObservation] = []
    left_out = list(material.left_out)
    for item in material.files[:MATERIAL_FILES]:
        if room <= 200:
            left_out.append(item.name)
            continue
        text, cut = item.text, item.cut
        if len(text) > room:
            text, cut = text[:room] + "\n... (provided material cut here)", True
        room -= len(text)
        shown.append(replace(item, text=text, cut=cut))
    left_out.extend(item.name for item in material.files[MATERIAL_FILES:])
    observation.material = shown
    observation.material_left_out = left_out


# ---- the whole delivery --------------------------------------------------------


async def _one(
    file: Delivered, instruments: Instruments, missing: _Missing
) -> FileObservation:
    kind = kind_of(file.name)
    try:
        if kind == "workbook":
            text, cut = await _workbook(file, instruments, missing)
        elif kind == "presentation":
            text, cut = await _presentation(file, instruments, missing)
        elif kind == "document":
            text, cut = await _document(file, instruments, missing)
        elif kind == "pdf":
            text, cut = await asyncio.to_thread(pdf_text, file.name, file.content)
            await _measured(missing, examiner_craft.pdf, file.name, file.content)
        elif kind == "web_page":
            text, cut = await _web_page(file, instruments, missing)
        elif kind == "image":
            text, cut = await asyncio.to_thread(image_text, file.name, file.content)
            await _measured(missing, examiner_craft.picture, file.name, file.content)
        else:
            text, cut = await asyncio.to_thread(
                plain_text, file.name, file.content, True
            )
    except Exception as error:  # noqa: BLE001 - a file nobody can read is a fact
        missing.codes.append(f"read:{type(error).__name__}")
        missing.measures.append(
            Measure(
                examiner_craft.OPENS,
                file.name,
                f"the file cannot be opened ({type(error).__name__})",
            )
        )
        return FileObservation(
            file.name,
            kind,
            f"UNREADABLE {file.name}: {type(error).__name__}",
            file.after_message,
            unreadable=True,
        )
    if len(text) > FILE:
        text, cut = text[:FILE] + "\n... (rest of this file not shown)", True
    return FileObservation(file.name, kind, text, file.after_message, cut)


def _warnings(files: Sequence[Delivered]) -> dict[str, str]:
    """What looks wrong in the files, by name (refused_files.warning)."""
    from services.orchestrator.refused_files import warning

    found = {file.name: warning(file.name, file.content) for file in files}
    return {name: remark for name, remark in found.items() if remark}


async def observe(
    files: Sequence[Delivered], instruments: Instruments, seconds: float
) -> Observation:
    """Describe every delivered file within the time given. Never raises:
    what could not be done is said in the text and listed in could_not_run."""
    started = time.monotonic()
    missing = _Missing(started + max(0.0, seconds))
    ordered = sorted(received(files), key=lambda file: file.name)
    refused = refusals(files)
    described = await asyncio.gather(
        *(_one(file, instruments, missing) for file in ordered[:FILES])
    )
    observation = Observation(
        files=list(described),
        names=[file.name for file in ordered],
        states={file.name: file.state for file in ordered if file.state},
        refused=refused,
        warnings=await asyncio.to_thread(_warnings, ordered),
    )
    if len(ordered) > FILES:
        observation.cut = True
        observation.files.append(
            FileObservation(
                f"({len(ordered) - FILES} more)",
                "file",
                f"... {len(ordered) - FILES} more file(s) are delivered and not "
                "described here (see the list above)",
            )
        )
    try:
        left = missing.left()
        run = None
        if left > 1:
            async with asyncio.timeout(left):
                run = await instruments.tests([file.name for file in ordered], left)
        if run is not None:
            observation.tests = (
                f"TESTS run with `{run.command}` (exit {run.exit_code})"
                + (f"; {run.note}" if run.note else "")
                + ":\n"
                + run.output[-TEST_OUTPUT:]
                + (
                    "\n(run in the workspace, which also holds the files that "
                    f"are not delivered: {sorted(refused)})"
                    if refused
                    else ""
                )
            )
    except Exception as error:  # noqa: BLE001 - said in the observation
        observation.tests = (
            f"TESTS: could not be run here ({missing.note('tests', error)})"
        )
    size = 0
    for item in observation.files:
        room = TOTAL - size
        if len(item.text) > room:
            item.text = item.text[: max(0, room)] + "\n... (observation cut here)"
            item.cut = True
        size += len(item.text)
    observation.cut = observation.cut or any(item.cut for item in observation.files)
    observation.could_not_run = list(missing.codes)
    observation.measures = list(missing.measures)
    observation.seconds = time.monotonic() - started
    return observation
