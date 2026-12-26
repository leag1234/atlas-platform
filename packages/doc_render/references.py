"""What a delivered workbook computes, and whether its formulas read the cells meant.

The evaluator (formulas.py) proves that each cached value is what its formula
computes; nothing proved that a formula reads the cells its author meant. An
independent tester opened workbooks delivered in project mode and recomputed
them (2026-12-24): a summary read the same cell of twelve monthly sheets, one
month had one more row, and there that cell was another line; in two of three
budget workbooks of a staging bench every total was off by one row (a total
summed the section label above its lines and left out the line right above
it, a balance read a line beside the total); another workbook had no data row
and every total was 0. Every formula calculated, and every model that read the
file was shown formula text, never values or what each formula reads, so the
answer quoted totals that were not the file's.

Structural readings only (positions, values, formula tokens; no words). The
label of a cell is the first text to its left in its row, else the first text
above it in its column (a range across a row is labelled by its columns).

- formula_view: each formula cell with its computed value and the labelled
  cells it reads, so a model reading the file sees what each total covers.
  Repeated sheets (twelve months) are shown once; the others only by the
  formulas that differ and a few values.
- formula_values and workbook_text: what each formula cell shows, as a person
  who opens the file sees it (the value cached in the file).
- findings, each refused once at publication (project_document_tools.py):
  aggregate_range_leaves_out_cells, a range whose own column (or row) holds
  typed numbers in every cell between its end and the formula's row (or
  column), wherever the formula is, or right above the first number of its
  block, when nothing else reads them; reference_beside_total, a formula
  adding or subtracting only typed numbers that each sit on the row beside a
  formula totalling their column; reference_reads_other_line, a formula that
  copies one cell whose own label (its line's or its column's) names exactly
  one line of the sheet it reads, another line than the one it reads;
  parallel_reference_misaligned, formulas of one column (or row) of a sheet,
  of the same shape, each reading another sheet (or the references of one
  sum), where most of the cells read share a label and one does not (a row
  was added or removed there); parallel_range_misses_row, a range of such a
  group that stops above a typed number on one sheet and not on most others;
  formula_reads_only_empty_cells, a formula whose every input, followed
  through the formulas it reads, is empty, in a workbook that holds no typed
  number at all, or while other sheets hold typed numbers in the shape of
  the range it reads (a summary totalling its own empty column while the
  monthly sheets hold the data); a calculation on its own row reads a row
  left to fill in, another formula of its column or row of the same shape
  reading data makes it a line to come, and an empty copy of a filled sheet
  is a sheet to fill in: none is one;
  value_copied_from_formula, typed numbers of one sheet, at least two in one
  row or column of a table, each equal to a result on another sheet: a
  formula cell no formula of the copying sheet reads (and that does not read
  the typed cell), the sum of a block of typed numbers of one column that no
  formula totals, or the sum of one cell over parallel sheets (same layout)
  that no formula adds up; never when the same value is typed on another
  sheet in the same role (a line or column of the same name: an input, such
  as a salary typed every month). Correct when the file opens, wrong after
  any edit (independent tester, 2026-12-26).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from io import BytesIO
import os
from typing import Any

from openpyxl import load_workbook
from openpyxl.formula import Tokenizer
from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import range_boundaries

STOPS = "aggregate_range_leaves_out_cells"
BESIDE = "reference_beside_total"
MISALIGNED = "parallel_reference_misaligned"
SHORT = "parallel_range_misses_row"
EMPTY = "formula_reads_only_empty_cells"
LABEL = "reference_reads_other_line"
COPIED = "value_copied_from_formula"
# Larger workbooks are not read here: what they compute stays unmeasured.
MAX_CELLS = 200_000
# How far a formula's inputs are followed through other formulas, and how many
# input cells one formula, or the index of read cells, may hold.
MAX_DEPTH = 8
MAX_INPUTS = 20_000
MAX_READ = 200_000
# A group needs this many sheets for a majority to say which line is meant.
MIN_SHEETS = 3
LABEL_CHARACTERS = 40
FORMULA_CHARACTERS = 80
# The view: formula lines per sheet, and its characters in all.
SHEET_LINES = 40
VIEW_CHARACTERS = 3500
# Copies: a typed value under this magnitude (a count, a rate, an index)
# equals some result elsewhere too often by chance and is never one; decimals
# are equal within half a cent, integers exactly; a copy is reported only
# with another in its row or column (a summary copies many values, one equal
# value is a coincidence); a block summed by hand holds at most MAX_BLOCK
# cells; the view lists at most VIEW_COPIES.
MIN_COPIED = 10
COPY_TOLERANCE = 0.005
MIN_COPIES = 2
MAX_BLOCK = 400
VIEW_COPIES = 6

Key = tuple[int, int]
Area = tuple[str, int, int, int, int]
Parsed = tuple[list[Area | None], str, bool, str]


@dataclass(frozen=True)
class Finding:
    """One formula of the workbook whose result cannot be right as written."""

    code: str
    sheet: str
    cell: str
    target_sheet: str = ""
    target: str = ""
    found: str = ""
    expected: str = ""
    suggestion: str = ""
    sheets: int = 0
    # The formula as the view shows it: its value and what it reads.
    view: str = ""

    @property
    def reason(self) -> str:
        """Machine-readable: the code, the formula cell, what it reads."""
        where = f"{self.code}:{self.cell}:sheet_{self.sheet}"
        target = self.target.replace(":", "_")
        if self.code == EMPTY:
            data = f":data_on_sheets:{self.sheets}" if self.sheets else ""
            return f"{where}:reads:{self.target}{data}"
        if self.code == COPIED:
            return (
                f"{where}:copies:{target}:sheet_{self.target_sheet}"
                f":{self.expected or 'result'}"
            )
        if self.code == STOPS:
            return f"{where}:range:{target}:leaves_out:{self.found.replace(':', '_')}"
        if self.code == LABEL:
            return (
                f"{where}:refers_to:{target}:sheet_{self.target_sheet}"
                f":line_named_at:{self.suggestion}"
            )
        if self.code == BESIDE:
            return (
                f"{where}:refers_to:{target}:sheet_{self.target_sheet}"
                f":total_at:{self.suggestion}"
            )
        return f"{where}:refers_to:{target}:sheet_{self.target_sheet}"


@dataclass
class _Book:
    order: list[str] = field(default_factory=list)
    grids: dict[str, dict[Key, Any]] = field(default_factory=dict)
    texts: dict[str, dict[Key, str]] = field(default_factory=dict)
    formulas: dict[str, dict[Key, str]] = field(default_factory=dict)
    parsed: dict[str, dict[Key, Parsed]] = field(default_factory=dict)
    # The value cached in the file for each formula cell.
    values: dict[str, dict[Key, Any]] = field(default_factory=dict)


def _coordinate(row: int, column: int) -> str:
    return f"{get_column_letter(column)}{row}"


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and not value.startswith("=")


def _value_text(cell: Any) -> str:
    """A stored value written as the person who opens the file sees it."""
    from .readback import number_text

    value = cell.value
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if _number(value):
        return number_text(value, cell.number_format)
    if hasattr(value, "isoformat"):
        return str(value.isoformat())
    return " ".join(str(value).split())


def _area(text: str, own: str, names: dict[str, str] | None = None) -> Area | None:
    """The sheet and bounds (left, top, right, bottom) a reference names.

    names maps each sheet title, folded, to the title: Excel compares sheet
    names without case, so t1!C8 reads sheet T1.
    """
    from .formulas import split_sheet

    named, text = split_sheet(text)
    sheet = own if named is None else (names or {}).get(named.casefold(), named)
    try:
        left, top, right, bottom = range_boundaries(text.replace("$", ""))
    except (TypeError, ValueError):
        return None
    if left is None or top is None or right is None or bottom is None:
        return None
    return sheet, left, top, right, bottom


def _operands(
    formula: str, own: str, names: dict[str, str] | None = None
) -> Parsed | None:
    """The references of a formula in order; its text with sheet names set
    aside; whether it only adds and subtracts; its text with every reference
    set aside ("@" copies one cell), which formulas of one region share."""
    try:
        tokens = Tokenizer(formula).items
    except Exception:  # noqa: BLE001 - a formula the tokenizer cannot read
        return None
    areas: list[Area | None] = []
    shape: list[str] = []
    additive = True
    abstract: list[str] = []
    for token in tokens:
        if token.type == "OPERAND" and token.subtype == "RANGE":
            areas.append(_area(token.value, own, names))
            address = token.value.rsplit("!", 1)[-1].replace("$", "")
            shape.append(("!" if "!" in token.value else "") + address)
            abstract.append("@" if ":" not in address else "@:@")
            continue
        shape.append(token.value)
        abstract.append(token.value)
        if token.type == "OPERATOR-INFIX":
            additive = additive and len(token.value) == 1 and token.value in "+-"
        elif token.type not in {"OPERATOR-PREFIX", "WHITE-SPACE"}:
            additive = False
    return areas, "".join(shape), additive, "".join(abstract)


def _read(raw: bytes) -> _Book | None:
    """Every written cell of every sheet, or None for what is not readable here."""
    try:
        formulas_book = load_workbook(BytesIO(raw), data_only=False)
    except Exception:  # noqa: BLE001 - not a workbook
        return None
    try:
        sheets = formulas_book.worksheets
        if sum((s.max_row or 0) * (s.max_column or 0) for s in sheets) > MAX_CELLS:
            return None
        values_book = load_workbook(BytesIO(raw), data_only=True)
        try:
            book = _Book()
            names = {sheet.title.casefold(): sheet.title for sheet in sheets}
            for sheet in sheets:
                cached = values_book[sheet.title]
                grid: dict[Key, Any] = {}
                texts: dict[Key, str] = {}
                formulas: dict[Key, str] = {}
                parsed: dict[Key, Parsed] = {}
                values: dict[Key, Any] = {}
                for row in sheet.iter_rows():
                    for cell in row:
                        if cell.value is None:
                            continue
                        key = (cell.row, cell.column)
                        grid[key] = cell.value
                        if cell.data_type == "f" and isinstance(cell.value, str):
                            formulas[key] = cell.value
                            found = _operands(cell.value, sheet.title, names)
                            if found is not None:
                                parsed[key] = found
                            texts[key] = _value_text(cached[cell.coordinate])
                            values[key] = cached[cell.coordinate].value
                        else:
                            texts[key] = _value_text(cell)
                book.order.append(sheet.title)
                book.grids[sheet.title] = grid
                book.texts[sheet.title] = texts
                book.formulas[sheet.title] = formulas
                book.parsed[sheet.title] = parsed
                book.values[sheet.title] = values
            return book
        finally:
            values_book.close()
    finally:
        formulas_book.close()


def _label(grid: dict[Key, Any], row: int, column: int, across: bool = False) -> str:
    """The first text left of the cell in its row, else above it in its column;
    across (a range along a row): its column's text above it first."""
    left = [(row, c) for c in range(column - 1, 0, -1)]
    above = [(r, column) for r in range(row - 1, 0, -1)]
    for key in (above + left) if across else (left + above):
        if _text(grid.get(key)):
            return str(grid[key])
    return ""


def _normal(text: str) -> str:
    return " ".join(text.split()).casefold()


def _short(text: str, limit: int = LABEL_CHARACTERS) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _constant_number(book: _Book, sheet: str, key: Key) -> bool:
    return key not in book.formulas[sheet] and _number(book.grids[sheet].get(key))


def _inside(area: Area, sheet: str, key: Key) -> bool:
    return (
        area[0] == sheet
        and area[1] <= key[1] <= area[3]
        and area[2] <= key[0] <= area[4]
    )


# The view ---------------------------------------------------------------------


def _reference(own: str, area: Area) -> str:
    sheet, left, top, right, bottom = area
    text = _coordinate(top, left)
    if (left, top) != (right, bottom):
        text += ":" + _coordinate(bottom, right)
    if sheet == own:
        return text
    from .formulas import quote_sheet

    return f"{quote_sheet(sheet)}!{text}"


def _reads(book: _Book, own: str, area: Area | None) -> str:
    if area is None:
        return "(a reference not read here)"
    sheet, left, top, right, bottom = area
    if sheet not in book.grids:
        return _reference(own, area) + " (no such sheet)"
    grid, texts = book.grids[sheet], book.texts[sheet]
    name = _reference(own, area)
    if (left, top) == (right, bottom):
        label = _label(grid, top, left)
        value = texts.get((top, left)) or "(empty)"
        return f"{name} [{_short(label)}] {value}" if label else f"{name} {value}"
    if left != right and top != bottom:
        cells = (right - left + 1) * (bottom - top + 1)
        filled = sum(
            1
            for r in range(top, min(bottom, top + MAX_INPUTS) + 1)
            for c in range(left, right + 1)
            if texts.get((r, c))
        )
        return f"{name} ({filled} of {cells} cells filled)"
    across = top == bottom
    keys = (
        [(top, c) for c in range(left, right + 1)]
        if across
        else [(r, left) for r in range(top, bottom + 1)]
    )
    if len(keys) > MAX_INPUTS:
        return name
    names = []
    for key in keys:
        label = _short(_label(grid, key[0], key[1], across)) or _coordinate(*key)
        names.append(label if texts.get(key) else f"{label} (empty)")
    if len(names) > 6:
        names = names[:3] + [f"… {len(names) - 5} more"] + names[-2:]
    return f"{name}: " + ", ".join(names)


def _line(book: _Book, sheet: str, key: Key) -> str:
    """One formula cell: where, its label, its value, its formula, what it reads."""
    label = _label(book.grids[sheet], *key)
    value = book.texts[sheet].get(key) or "(no computed value)"
    formula = _short(book.formulas[sheet][key], FORMULA_CHARACTERS)
    parsed = book.parsed[sheet].get(key)
    reads = "; ".join(_reads(book, sheet, area) for area in parsed[0]) if parsed else ""
    from .formulas import quote_sheet

    return (
        f"{quote_sheet(sheet)}!{_coordinate(*key)}"
        + (f" [{_short(label)}]" if label else "")
        + f" = {value} ({formula})"
        + (f" reads {reads}" if reads else "")
    )


def _view(book: _Book, limit: int) -> str:
    lines: list[str] = []
    models: list[tuple[str, dict[Key, str]]] = []
    for sheet in book.order:
        formulas = book.formulas[sheet]
        if not formulas:
            continue
        keys = sorted(formulas)
        shapes = {
            key: book.parsed[sheet][key][1] if key in book.parsed[sheet] else ""
            for key in keys
        }
        model = None
        for name, known in models:
            same = sum(1 for key in keys if known.get(key) == shapes[key])
            if same * 2 > len(keys) and same * 2 > len(known):
                model = name, known
                break
        shown = keys
        if model is None:
            models.append((sheet, shapes))
        else:
            name, known = model
            shown = [key for key in keys if known.get(key) != shapes[key]]
            values = ", ".join(
                f"{_coordinate(*key)} {book.texts[sheet].get(key) or '(none)'}"
                for key in keys
                if key not in shown
            )
            lines.append(
                f"{sheet}: {len(keys) - len(shown)} formulas as on sheet {name}"
                f" (values {_short(values, 160)})"
                + ("; differing formulas:" if shown else "")
            )
        for key in shown[:SHEET_LINES]:
            lines.append(_line(book, sheet, key))
        if len(shown) > SHEET_LINES:
            lines.append(f"{sheet}: {len(shown) - SHEET_LINES} more formulas")
    if not lines:
        return ""
    text = "Formulas (value, formula, the labelled cells each reads):"
    for line in lines:
        if len(text) + len(line) + 1 > limit:
            return text + "\n…"
        text += "\n" + line
    return text


def formula_view(raw: bytes, limit: int = VIEW_CHARACTERS) -> str:
    """Each formula cell with its value and the labelled cells it reads,
    after the typed values that copy a result of another sheet."""
    book = _read(raw)
    if book is None:
        return ""
    copies = _copies(book) if dependencies_enabled() else []
    head = ""
    if copies:
        head = "Typed values equal to a result of another sheet (not linked):"
        for finding in copies[:VIEW_COPIES]:
            head += "\n" + finding.view
        if len(copies) > VIEW_COPIES:
            head += f"\n{len(copies) - VIEW_COPIES} more typed copies"
        head = head[: limit // 2]
    body = _view(book, limit - len(head) - 1 if head else limit)
    return "\n".join(part for part in (head, body) if part)


def formula_values(raw: bytes) -> dict[tuple[str, str], str]:
    """Per (sheet title, cell), what a formula cell shows: the value cached in
    the file (formulas.py computed it for a workbook the renderer built, the
    office engine for one it built). A formula without one is left out."""
    book = _read(raw)
    if book is None:
        return {}
    return {
        (sheet, _coordinate(*key)): text
        for sheet in book.order
        for key in book.formulas[sheet]
        if (text := book.texts[sheet].get(key))
    }


def workbook_text(raw: bytes) -> str:
    """Every sheet, row by row, formula cells shown as computed (a workbook
    built without the renderer's content: its own text lists formula text)."""
    book = _read(raw)
    if book is None:
        return ""
    lines: list[str] = []
    for sheet in book.order:
        lines.append(f"Sheet {sheet}")
        rows: dict[int, dict[int, str]] = {}
        for (row, column), text in book.texts[sheet].items():
            if text:
                rows.setdefault(row, {})[column] = text
        for row in sorted(rows):
            cells = rows[row]
            lines.append(" | ".join(cells.get(c, "") for c in range(1, max(cells) + 1)))
    return "\n".join(lines)


# Findings ---------------------------------------------------------------------


def _read_cells(book: _Book) -> set[tuple[str, int, int]] | None:
    """Every cell some formula reads, or None past the bound."""
    read: set[tuple[str, int, int]] = set()
    for sheet in book.order:
        for parsed in book.parsed[sheet].values():
            for area in parsed[0]:
                if area is None:
                    continue
                target, left, top, right, bottom = area
                if (right - left + 1) * (bottom - top + 1) > MAX_INPUTS:
                    return None
                for r in range(top, bottom + 1):
                    for c in range(left, right + 1):
                        read.add((target, r, c))
                if len(read) > MAX_READ:
                    return None
    return read


def _kept(book: _Book, sheet: str, cell: Key, readers: list[Key]) -> bool:
    """Whether one of these formula cells reads the cell."""
    return any(
        area is not None and _inside(area, sheet, cell)
        for reader in readers
        if (parsed := book.parsed[sheet].get(reader)) is not None
        for area in parsed[0]
    )


def _stops_short(book: _Book) -> list[Finding]:
    """Ranges that stop before typed numbers of their own column (or row).

    The column is the range's, wherever the formula is: a total written in
    the next column summed the section label and the first lines and left
    out the line right above its own row (staging bench, 2026-12-24). The
    numbers left out fill every cell between the range and the formula's row,
    and neither this formula nor one written between them reads them.
    """
    read = _read_cells(book)
    findings: list[Finding] = []
    for sheet in book.order:
        grid = book.grids[sheet]
        formulas_by_row: dict[int, list[Key]] = {}
        for key in book.parsed[sheet]:
            formulas_by_row.setdefault(key[0], []).append(key)
        for key, parsed in book.parsed[sheet].items():
            row, column = key
            for area in parsed[0]:
                if area is None or area[0] != sheet:
                    continue
                _, left, top, right, bottom = area
                left_out: list[Key] = []
                if left == right and top < bottom < row:
                    between = [(i, left) for i in range(bottom + 1, row)]
                    readers = [key] + [
                        k
                        for i in range(bottom + 1, row)
                        for k in formulas_by_row.get(i, [])
                    ]
                    if between and all(
                        _constant_number(book, sheet, cell)
                        and not _kept(book, sheet, cell, readers)
                        for cell in between
                    ):
                        left_out = between
                    elif read is not None and top > 2:
                        # The first number of its block, under a label or an
                        # empty cell, with a header above: read by nothing.
                        above = (top - 1, left)
                        if (
                            _constant_number(book, sheet, above)
                            and not _number(grid.get((top - 2, left)))
                            and (sheet, *above) not in read
                            and any(
                                _text(grid.get((i, left)))
                                for i in range(top - 2, 0, -1)
                            )
                        ):
                            left_out = [above]
                elif top == bottom == row and left < right < column:
                    between = [(row, j) for j in range(right + 1, column)]
                    readers = [key] + [
                        (row, j)
                        for j in range(right + 1, column)
                        if (row, j) in book.parsed[sheet]
                    ]
                    if between and all(
                        _constant_number(book, sheet, cell)
                        and not _kept(book, sheet, cell, readers)
                        for cell in between
                    ):
                        left_out = between
                if not left_out:
                    continue
                found = _coordinate(*left_out[0])
                if len(left_out) > 1:
                    found += ":" + _coordinate(*left_out[-1])
                findings.append(
                    Finding(
                        STOPS,
                        sheet,
                        _coordinate(*key),
                        sheet,
                        _reference(sheet, area),
                        found,
                        view=_line(book, sheet, key),
                    )
                )
    return findings


def _total_beside(book: _Book, sheet: str, key: Key) -> Key | None:
    """A formula on the row right above or below a typed number, in any
    column, that totals the number's column over a range reaching it (or
    stopping right above it)."""
    if sheet not in book.grids or not _constant_number(book, sheet, key):
        return None
    row, column = key
    for neighbour, parsed in book.parsed[sheet].items():
        if neighbour[0] not in (row - 1, row + 1):
            continue
        for area in parsed[0]:
            if (
                area is not None
                and area[0] == sheet
                and area[1] == area[3] == column
                and area[2] < area[4]
                and area[2] <= row <= area[4] + 1
                and not (neighbour[1] == column and area[2] <= neighbour[0] <= area[4])
            ):
                return neighbour
    return None


def _beside_totals(book: _Book) -> list[Finding]:
    findings: list[Finding] = []
    for sheet in book.order:
        for key, (areas, _, additive, _) in book.parsed[sheet].items():
            if not additive or len(areas) < 2:
                continue
            singles = [a for a in areas if a is not None and a[1:3] == a[3:5]]
            if len(singles) != len(areas):
                continue
            beside = [_total_beside(book, a[0], (a[2], a[1])) for a in singles]
            if any(total is None for total in beside):
                continue
            if any(a[0] == sheet and a[2] == key[0] for a in singles):
                # Beside its own row (a share of a line): not a total's role.
                continue
            for area, total in zip(singles, beside, strict=True):
                assert total is not None
                findings.append(
                    Finding(
                        BESIDE,
                        sheet,
                        _coordinate(*key),
                        area[0],
                        _coordinate(area[2], area[1]),
                        suggestion=_coordinate(*total),
                        view=_line(book, sheet, key),
                    )
                )
    return findings


Member = tuple[str, Key, int, int, int, int]


def _groups(book: _Book) -> list[dict[str, Member]]:
    """Parallel references, grouped by where the formulas are, never by the
    address they read (sheets of different lengths keep a total at different
    rows): formulas of one column (or one row) of a sheet with the same shape
    once every reference is set aside, each reading the same position of its
    shape on another sheet; and the references of one formula that only adds
    and subtracts. Per group, the first reference of each sheet read, with
    the formula that reads it and the bounds it reads."""
    groups: dict[tuple[Any, ...], dict[str, Member]] = {}
    for sheet in book.order:
        for key, (areas, _, additive, abstract) in book.parsed[sheet].items():
            row, column = key
            for position, area in enumerate(areas):
                if area is None or area[0] not in book.grids or area[0] == sheet:
                    continue
                target, left, top, right, bottom = area
                member = (sheet, key, left, top, right, bottom)
                keys: list[tuple[Any, ...]] = [
                    ("column", sheet, column, abstract, position),
                    ("row", sheet, row, abstract, position),
                ]
                if additive and (left, top) == (right, bottom):
                    keys.append(("in", sheet, key))
                for group in keys:
                    groups.setdefault(group, {}).setdefault(target, member)
    return [found for found in groups.values() if len(found) >= MIN_SHEETS]


def _majority(values: dict[str, str]) -> str | None:
    """The value more than half of the sheets share, if any."""
    if len(values) < MIN_SHEETS:
        return None
    value, count = Counter(values.values()).most_common(1)[0]
    return value if count * 2 > len(values) else None


def _misaligned(book: _Book, members: dict[str, Member]) -> list[Finding]:
    if any(m[2:4] != m[4:6] for m in members.values()):
        return []
    labels: dict[str, str] = {}
    shown: dict[str, str] = {}
    for target, (_, _, left, top, _, _) in members.items():
        label = _label(book.grids[target], top, left)
        if label:
            labels[target] = _normal(label)
            shown.setdefault(labels[target], label)
    expected = _majority(labels)
    if expected is None:
        return []
    findings: list[Finding] = []
    for target, label in labels.items():
        if label == expected:
            continue
        sheet, key, left, top, _, _ = members[target]
        grid = book.grids[target]
        rows = [
            row
            for row in range(1, max((r for r, _ in grid), default=0) + 1)
            if row != top and _normal(_label(grid, row, left)) == expected
        ]
        findings.append(
            Finding(
                MISALIGNED,
                sheet,
                _coordinate(*key),
                target,
                _coordinate(top, left),
                _short(shown[label]),
                _short(shown[expected]),
                _coordinate(rows[0], left) if len(rows) == 1 else "",
                len(labels),
                _line(book, sheet, key),
            )
        )
    return findings


def _short_ranges(book: _Book, members: dict[str, Member]) -> list[Finding]:
    if any(m[2:4] == m[4:6] or m[2] != m[4] for m in members.values()):
        return []

    def below(target: str, row: int) -> bool:
        _, _, left, _, right, _ = members[target]
        return any(
            _constant_number(book, target, (row, c)) for c in range(left, right + 1)
        )

    typed = {
        target: "yes" if below(target, member[5] + 1) else "no"
        for target, member in members.items()
    }
    if _majority(typed) != "no":
        return []
    findings: list[Finding] = []
    for target, answer in typed.items():
        if answer != "yes":
            continue
        sheet, key, left, top, right, bottom = members[target]
        last = bottom + 1
        while below(target, last + 1) and last - bottom < MAX_INPUTS:
            last += 1
        span = f"{_coordinate(top, left)}:{get_column_letter(right)}"
        findings.append(
            Finding(
                SHORT,
                sheet,
                _coordinate(*key),
                target,
                f"{span}{bottom}",
                found=_coordinate(bottom + 1, left),
                suggestion=f"{span}{last}",
                sheets=len(typed),
                view=_line(book, sheet, key),
            )
        )
    return findings


def _left_label(grid: dict[Key, Any], row: int, column: int) -> str:
    """The first text left of the cell in its row (its line's name)."""
    for left in range(column - 1, 0, -1):
        if _text(grid.get((row, left))):
            return str(grid[(row, left)])
    return ""


def _line_names(book: _Book, sheet: str) -> dict[str, dict[int, list[int]]]:
    """Per normalised line name of a sheet, the rows it names and the columns
    of the values (typed numbers or formulas) on each."""
    grid = book.grids[sheet]
    names: dict[str, dict[int, list[int]]] = {}
    for (row, column), value in sorted(grid.items()):
        if not (_number(value) or (row, column) in book.formulas[sheet]):
            continue
        name = _normal(_left_label(grid, row, column))
        if name:
            names.setdefault(name, {}).setdefault(row, []).append(column)
    return names


def _other_labels(book: _Book) -> list[Finding]:
    """A formula that copies one cell, whose own label (its line's name or its
    column's) names exactly one line of the sheet it reads, while the cell it
    reads is on a line of another name: a summary column "total" reading a
    line beside the total. Two labels of the file compared, exactly."""
    names: dict[str, dict[str, dict[int, list[int]]]] = {}
    findings: list[Finding] = []
    for sheet in book.order:
        grid = book.grids[sheet]
        for key, (areas, _, _, abstract) in book.parsed[sheet].items():
            if len(areas) != 1 or areas[0] is None or abstract != "@":
                continue
            target, left, top, right, bottom = areas[0]
            if (left, top) != (right, bottom) or target not in book.grids:
                continue
            found = _normal(_left_label(book.grids[target], top, left))
            if not found:
                continue
            own = [
                label
                for label in (
                    _left_label(grid, *key),
                    _label(grid, key[0], key[1], across=True),
                )
                if label
            ]
            if any(_normal(label) == found for label in own):
                continue
            if target not in names:
                names[target] = _line_names(book, target)
            for label in own:
                lines = names[target].get(_normal(label), {})
                lines = {
                    row: columns
                    for row, columns in lines.items()
                    if not (target == sheet and row == key[0])
                }
                if len(lines) != 1:
                    continue
                row, columns = next(iter(lines.items()))
                if row == top:
                    continue
                column = left if left in columns else columns[0]
                findings.append(
                    Finding(
                        LABEL,
                        sheet,
                        _coordinate(*key),
                        target,
                        _coordinate(top, left),
                        _short(_left_label(book.grids[target], top, left)),
                        _short(label),
                        _coordinate(row, column),
                        view=_line(book, sheet, key),
                    )
                )
                break
    return findings


def _empty(
    book: _Book, sheet: str, key: Key, depth: int, visited: set[tuple[str, int, int]]
) -> bool | None:
    """Whether every input of the formula is empty; None when not measured."""
    parsed = book.parsed[sheet].get(key)
    if parsed is None or any(area is None for area in parsed[0]):
        return None
    if not parsed[0]:
        # A formula of constants is a value.
        return False
    for area in parsed[0]:
        assert area is not None
        target, left, top, right, bottom = area
        if target not in book.grids:
            return None
        if (right - left + 1) * (bottom - top + 1) > MAX_INPUTS:
            return None
        grid, formulas = book.grids[target], book.formulas[target]
        for row in range(top, bottom + 1):
            for column in range(left, right + 1):
                if (target, row, column) in visited:
                    continue
                visited.add((target, row, column))
                if len(visited) > MAX_INPUTS:
                    return None
                if (row, column) in formulas:
                    if depth >= MAX_DEPTH:
                        return None
                    inner = _empty(book, target, (row, column), depth + 1, visited)
                    if inner is not True:
                        return inner
                elif grid.get((row, column)) not in (None, ""):
                    return False
    return True


def _filled_line(book: _Book, other: str, area: Area) -> bool:
    """Whether the sheet holds typed numbers in the shape of the area: two in
    one column within its rows (in one row within its columns, for a range
    along a row), or one at its cell."""
    _, left, top, right, bottom = area
    if (left, top) == (right, bottom):
        return _constant_number(book, other, (top, left))
    across = top == bottom
    counts: Counter[int] = Counter()
    for row, column in book.grids[other]:
        if not _constant_number(book, other, (row, column)):
            continue
        if across and left <= column <= right:
            counts[row] += 1
        elif not across and top <= row <= bottom:
            counts[column] += 1
    return any(count >= 2 for count in counts.values())


def _same_layout(book: _Book, sheet: str, other: str) -> bool:
    """Whether most texts of the sheet are at the same cells of the other one
    (an empty copy of a sheet: a month to come)."""
    texts = {
        key: _normal(str(value))
        for key, value in book.grids[sheet].items()
        if _text(value) and key not in book.formulas[sheet]
    }
    if not texts:
        return False
    grid = book.grids[other]
    same = sum(
        1
        for key, value in texts.items()
        if _text(grid.get(key)) and _normal(str(grid[key])) == value
    )
    return same * 2 > len(texts)


def _data_elsewhere(
    book: _Book,
    sheet: str,
    key: Key,
    areas: list[Area],
    peers: list[Key],
    emptiness: dict[tuple[str, Key], bool | None],
) -> list[str]:
    """The sheets holding typed numbers where an empty-input formula reads
    nothing, or none when its emptiness is by design."""
    for peer in peers:
        if peer == key:
            continue
        if (sheet, peer) not in emptiness:
            emptiness[(sheet, peer)] = _empty(book, sheet, peer, 0, set())
        if emptiness[(sheet, peer)] is False:
            # A line to come: another formula of its column (or row), of the
            # same shape, reads data.
            return []
    read = {area[0] for area in areas}
    found: list[str] = []
    for other in book.order:
        if other == sheet or other in read:
            continue
        if not any(_filled_line(book, other, area) for area in areas):
            continue
        if any(_same_layout(book, target, other) for target in read):
            # The empty range is on a copy of a filled sheet: one to fill in.
            return []
        found.append(other)
    return found


def _empty_inputs(book: _Book) -> list[Finding]:
    typed = any(
        _constant_number(book, sheet, key)
        for sheet in book.order
        for key in book.grids[sheet]
    )
    if typed and not dependencies_enabled():
        return []
    from .formulas import quote_sheet

    emptiness: dict[tuple[str, Key], bool | None] = {}
    findings: list[Finding] = []
    for sheet in book.order:
        # Formulas of one shape per row and per column of the sheet.
        lines: dict[tuple[str, str, int], list[Key]] = {}
        for key, parsed in book.parsed[sheet].items():
            lines.setdefault((parsed[3], "row", key[0]), []).append(key)
            lines.setdefault((parsed[3], "column", key[1]), []).append(key)
        for key, (areas, _, _, abstract) in book.parsed[sheet].items():
            if not areas or any(area is None for area in areas):
                continue
            if all(
                a is not None and a[0] == sheet and a[2] == a[4] == key[0]
                for a in areas
            ):
                # A calculation on its own row: a row left to fill in.
                continue
            if (sheet, key) not in emptiness:
                emptiness[(sheet, key)] = _empty(book, sheet, key, 0, set())
            if emptiness[(sheet, key)] is not True:
                continue
            known = [a for a in areas if a is not None]
            data: list[str] = []
            if typed:
                # A workbook with data: an empty month or line is one to fill
                # in (a tracker), unless the data sits elsewhere in the shape
                # this formula reads (a summary over nothing).
                peers = (
                    lines[(abstract, "row", key[0])]
                    + lines[(abstract, "column", key[1])]
                )
                data = _data_elsewhere(book, sheet, key, known, peers, emptiness)
                if not data:
                    continue
            read = ",".join(
                f"{_reference(a[0], a).replace(':', '_')}:sheet_{a[0]}" for a in known
            )
            findings.append(
                Finding(
                    EMPTY,
                    sheet,
                    _coordinate(*key),
                    target=read,
                    found=_short(", ".join(quote_sheet(s) for s in data), 120),
                    sheets=len(data),
                    view=_line(book, sheet, key),
                )
            )
    return findings


# Copied values -----------------------------------------------------------------


def dependencies_enabled() -> bool:
    """ATLAS_FILE_DEPENDENCIES=off leaves out value_copied_from_formula and
    the empty-input rule of a workbook that holds data (ATLAS_FILE_SUBSTANCE
    turns every check off)."""
    return os.environ.get("ATLAS_FILE_DEPENDENCIES", "on").strip().lower() != "off"


def _cents(value: float) -> int:
    return round(float(value) * 100)


def _equal(first: float, second: float) -> bool:
    if float(first).is_integer() and float(second).is_integer():
        return first == second
    return abs(first - second) <= COPY_TOLERANCE


def _reads_by_sheet(book: _Book) -> dict[str, set[tuple[str, int, int]]] | None:
    """Per sheet, every cell its formulas read, or None past the bound."""
    reads: dict[str, set[tuple[str, int, int]]] = {}
    total = 0
    for sheet in book.order:
        found = reads.setdefault(sheet, set())
        for parsed in book.parsed[sheet].values():
            for area in parsed[0]:
                if area is None:
                    continue
                target, left, top, right, bottom = area
                if (right - left + 1) * (bottom - top + 1) > MAX_INPUTS:
                    return None
                before = len(found)
                found.update(
                    (target, r, c)
                    for r in range(top, bottom + 1)
                    for c in range(left, right + 1)
                )
                total += len(found) - before
                if total > MAX_READ:
                    return None
    return reads


def _inputs(
    book: _Book,
    sheet: str,
    key: Key,
    found: set[tuple[str, int, int]],
    depth: int = 0,
) -> bool:
    """Adds every cell the formula reads, followed through the formulas it
    reads, to found; False when not measured."""
    parsed = book.parsed[sheet].get(key)
    if parsed is None:
        return False
    for area in parsed[0]:
        if area is None:
            return False
        target, left, top, right, bottom = area
        if (right - left + 1) * (bottom - top + 1) > MAX_INPUTS:
            return False
        for row in range(top, bottom + 1):
            for column in range(left, right + 1):
                cell = (target, row, column)
                if cell in found:
                    continue
                found.add(cell)
                if len(found) > MAX_INPUTS:
                    return False
                if (row, column) in book.formulas.get(target, {}):
                    if depth >= MAX_DEPTH:
                        return False
                    if not _inputs(book, target, (row, column), found, depth + 1):
                        return False
    return True


Inputs = set[tuple[str, int, int]]


def _computed_from(
    book: _Book, sheet: str, key: Key, cache: dict[tuple[str, Key], Inputs | None]
) -> Inputs | None:
    """The cells a formula result is computed from, followed through the
    formulas it reads, or None when not measured. A formula that only copies
    a typed cell (=B9) is a result too: a typed value equal to it is also
    equal to that typed input, and the role rule of _copies decides."""
    if (sheet, key) not in cache:
        found: Inputs = set()
        cache[(sheet, key)] = found if _inputs(book, sheet, key, found) else None
    return cache[(sheet, key)]


# A typed value copies a formula result, the sum of a block of typed numbers,
# or the sum of the same cell over several sheets.
RESULT = "result"
BLOCK = "sum"
SHEETS = "sheets"
# Sums of one cell over sheets are measured up to this many sheets.
MAX_SUMMED_SHEETS = 60
Source = tuple[float, Area, str, tuple[str, ...]]


def _sources(book: _Book) -> dict[int, list[Source]]:
    """The results a typed value may copy, by cents: every formula cell with
    a number; every block of two or more typed numbers of one column (a block
    ends at an empty or non-number cell) that no formula's range covers
    whole, with its sum; and the sum of one cell over parallel sheets (a
    yearly total of monthly lines), unless one formula reads that cell on
    each of them."""
    covering: dict[str, list[Area]] = {}
    together: dict[Key, list[frozenset[str]]] = {}
    for sheet in book.order:
        for parsed in book.parsed[sheet].values():
            singles: dict[Key, set[str]] = {}
            for area in parsed[0]:
                if area is None:
                    continue
                covering.setdefault(area[0], []).append(area)
                if area[1:3] == area[3:5]:
                    singles.setdefault((area[2], area[1]), set()).add(area[0])
            for cell, read in singles.items():
                if len(read) >= MIN_SHEETS:
                    together.setdefault(cell, []).append(frozenset(read))
    index: dict[int, list[Source]] = {}

    def add(value: float, area: Area, kind: str, sheets: tuple[str, ...] = ()) -> None:
        if abs(value) >= MIN_COPIED:
            index.setdefault(_cents(value), []).append(
                (float(value), area, kind, sheets)
            )

    numbers: dict[Key, dict[str, float]] = {}
    for sheet in book.order:
        cached = book.values[sheet]
        for key, written in book.grids[sheet].items():
            formula = key in book.formulas[sheet]
            value = cached[key] if formula and key in cached else written
            if not _number(value):
                continue
            if formula:
                add(float(value), (sheet, key[1], key[0], key[1], key[0]), RESULT)
            numbers.setdefault(key, {})[sheet] = float(value)
        columns: dict[int, list[int]] = {}
        for key in book.grids[sheet]:
            if _constant_number(book, sheet, key):
                columns.setdefault(key[1], []).append(key[0])
        for column, rows in columns.items():
            rows.sort()
            first = 0
            for end in range(1, len(rows) + 1):
                if end < len(rows) and rows[end] == rows[end - 1] + 1:
                    continue
                top, bottom = rows[first], rows[end - 1]
                first = end
                if not 2 <= bottom - top + 1 <= MAX_BLOCK:
                    continue
                if any(
                    a[1] <= column <= a[3] and a[2] <= top and bottom <= a[4]
                    for a in covering.get(sheet, [])
                ):
                    continue
                total = sum(
                    book.grids[sheet][(r, column)] for r in range(top, bottom + 1)
                )
                add(total, (sheet, column, top, column, bottom), BLOCK)
    if len(book.order) > MAX_SUMMED_SHEETS:
        return index
    for family in _families(book):
        for key, values in numbers.items():
            group = tuple(sheet for sheet in family if sheet in values)
            if len(group) < MIN_SHEETS:
                continue
            if any(set(group) <= read for read in together.get(key, [])):
                continue
            area = (group[0], key[1], key[0], key[1], key[0])
            add(sum(values[sheet] for sheet in group), area, SHEETS, group)
    return index


def _families(book: _Book) -> list[tuple[str, ...]]:
    """Parallel sheets (twelve months): sheets of MIN_SHEETS or more with the
    same layout, most of their texts at the same cells."""
    families: list[list[str]] = []
    for sheet in book.order:
        for family in families:
            if _same_layout(book, sheet, family[0]) and _same_layout(
                book, family[0], sheet
            ):
                family.append(sheet)
                break
        else:
            families.append([sheet])
    return [tuple(family) for family in families if len(family) >= MIN_SHEETS]


def _near(index: dict[int, list[Any]], value: float) -> list[Any]:
    cents = _cents(value)
    return [
        entry
        for step in (cents - 1, cents, cents + 1)
        for entry in index.get(step, [])
        if _equal(value, entry[0])
    ]


def _roles(grid: dict[Key, Any], key: Key) -> set[str]:
    """The names of a cell's role: its line's name and its column's header."""
    row, column = key
    above = next(
        (
            str(grid[(r, column)])
            for r in range(row - 1, 0, -1)
            if _text(grid.get((r, column)))
        ),
        "",
    )
    return {
        name
        for name in (_normal(_left_label(grid, row, column)), _normal(above))
        if name
    }


def _copies(book: _Book) -> list[Finding]:
    """Typed numbers that equal a result of another sheet, two or more in
    one row or column of a sheet. A copy needs a result as its source, never
    another typed input: the same value typed on another sheet in the same
    role (a line or column of the same name) is an input, such as a salary
    typed every month."""
    reads = _reads_by_sheet(book)
    if reads is None:
        return []
    index = _sources(book)
    if not index:
        return []
    typed: dict[int, list[tuple[float, str, Key]]] = {}
    for sheet in book.order:
        for key, value in book.grids[sheet].items():
            if _constant_number(book, sheet, key) and abs(value) >= MIN_COPIED:
                typed.setdefault(_cents(value), []).append((float(value), sheet, key))
    cache: dict[tuple[str, Key], Inputs | None] = {}

    def result_of(sheet: str, key: Key, origin: str, cell: Key) -> bool:
        """Whether a formula cell is a result not computed from the typed cell."""
        found = _computed_from(book, origin, cell, cache)
        return found is not None and (sheet, *key) not in found

    def source_fits(sheet: str, key: Key, source: Source) -> bool:
        _, area, kind, sheets = source
        cell = (area[2], area[1])
        if kind == SHEETS:
            # Summed over parallel sheets, none of them computed from the
            # typed value (a share of it).
            return sheet not in sheets and all(
                cell not in book.formulas[other] or result_of(sheet, key, other, cell)
                for other in sheets
            )
        if area[0] == sheet:
            return False
        if kind == BLOCK:
            return True
        # A result the copying sheet never refers to.
        return (area[0], *cell) not in reads[sheet] and result_of(
            sheet, key, area[0], cell
        )

    from .formulas import quote_sheet

    findings: list[Finding] = []
    for sheet in book.order:
        grid = book.grids[sheet]
        matched: dict[Key, list[Source]] = {}
        for key, value in grid.items():
            if not _constant_number(book, sheet, key) or abs(value) < MIN_COPIED:
                continue
            if not _label(grid, *key):
                continue
            near = _near(index, value)
            if not near:
                continue
            roles = _roles(grid, key)
            if any(
                other != sheet and roles & _roles(book.grids[other], place)
                for _, other, place in _near(typed, value)
            ):
                continue
            kept = [source for source in near if source_fits(sheet, key, source)]
            if kept:
                matched[key] = kept
        rows = Counter(key[0] for key in matched)
        columns = Counter(key[1] for key in matched)
        used: set[tuple[Area, tuple[str, ...]]] = set()
        kinds = (RESULT, BLOCK, SHEETS)
        for key in sorted(matched):
            if rows[key[0]] < MIN_COPIES and columns[key[1]] < MIN_COPIES:
                continue
            options = sorted(
                matched[key],
                key=lambda option: (
                    kinds.index(option[2]),
                    (option[1], option[3]) in used,
                    book.order.index(option[1][0]),
                    option[1][2],
                    option[1][1],
                ),
            )
            _, area, kind, sheets = options[0]
            used.add((area, sheets))
            address = _reference(area[0], area)
            if kind == SHEETS:
                cells = [f"{quote_sheet(other)}!{address}" for other in sheets]
                suggestion = "=SUM(" + ",".join(cells) + ")"
                parts = [
                    f"{quote_sheet(other)} "
                    + (book.texts[other].get((area[2], area[1])) or "(empty)")
                    for other in sheets
                ]
                if len(parts) > 4:
                    parts = parts[:2] + [f"… {len(parts) - 3} more"] + parts[-1:]
                source = f"the sum of {address} on {len(sheets)} sheets: " + ", ".join(
                    parts
                )
            elif kind == BLOCK:
                suggestion = f"=SUM({_reference(sheet, area)})"
                source = "the typed numbers " + _reads(book, sheet, area)
            else:
                suggestion = f"={_reference(sheet, area)}"
                source = _line(book, area[0], (area[2], area[1]))
            label = _label(grid, *key)
            value = book.texts[sheet].get(key, "")
            findings.append(
                Finding(
                    COPIED,
                    sheet,
                    _coordinate(*key),
                    area[0],
                    address,
                    value,
                    kind,
                    suggestion,
                    len(sheets) if kind == SHEETS else len(options),
                    f"{quote_sheet(sheet)}!{_coordinate(*key)}"
                    + (f" [{_short(label)}]" if label else "")
                    + f" = {value} (typed) equals {source}",
                )
            )
    return findings


def findings(raw: bytes) -> list[Finding]:
    """What a built workbook computes wrong by its structure, in a stable order."""
    book = _read(raw)
    if book is None:
        return []
    found: dict[tuple[str, str, str, str, str], Finding] = {}
    parallel: list[Finding] = []
    for members in _groups(book):
        parallel += _misaligned(book, members) + _short_ranges(book, members)
    structural = _stops_short(book) + _beside_totals(book) + _other_labels(book)
    for finding in structural + parallel:
        found.setdefault(
            (
                finding.code,
                finding.sheet,
                finding.cell,
                finding.target_sheet,
                finding.target,
            ),
            finding,
        )
    copies = _copies(book) if dependencies_enabled() else []
    return list(found.values()) + copies + _empty_inputs(book)
