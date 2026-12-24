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
  aggregate_range_leaves_out_cells, a range in the formula's own column (or
  row) that stops right above typed numbers lying between it and the formula,
  or right below the first number of its block, when nothing else reads them;
  reference_beside_total, a formula adding or subtracting only typed numbers
  that each sit right beside the formula totalling their column;
  parallel_reference_misaligned, formulas reading the same cell of several
  sheets (one formula, or formulas of the same shape once sheet names are set
  aside) where most sheets label that cell alike and one does not (a row was
  added or removed there); parallel_range_misses_row, a range of such a group
  that stops above a typed number on one sheet and not on most others;
  formula_reads_only_empty_cells, in a workbook that holds no typed number
  at all, a formula whose every input, followed through the formulas it
  reads, is empty (a calculation on its own row reads a row left to fill in,
  which a table to complete holds by design: not one).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from io import BytesIO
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

Key = tuple[int, int]
Area = tuple[str, int, int, int, int]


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
            return f"{where}:reads:{self.target}"
        if self.code == STOPS:
            return f"{where}:range:{target}:leaves_out:{self.found.replace(':', '_')}"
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
    parsed: dict[str, dict[Key, tuple[list[Area | None], str, bool]]] = field(
        default_factory=dict
    )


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


def _area(text: str, own: str) -> Area | None:
    """The sheet and bounds (left, top, right, bottom) a reference names."""
    sheet = own
    if "!" in text:
        sheet, text = text.rsplit("!", 1)
        if len(sheet) >= 2 and sheet[0] == sheet[-1] == "'":
            sheet = sheet[1:-1].replace("''", "'")
    try:
        left, top, right, bottom = range_boundaries(text.replace("$", ""))
    except (TypeError, ValueError):
        return None
    if left is None or top is None or right is None or bottom is None:
        return None
    return sheet, left, top, right, bottom


def _operands(formula: str, own: str) -> tuple[list[Area | None], str, bool] | None:
    """The references of a formula in order; its text with sheet names set
    aside (two formulas of the same shape read the same cells of other
    sheets); whether it only adds and subtracts."""
    try:
        tokens = Tokenizer(formula).items
    except Exception:  # noqa: BLE001 - a formula the tokenizer cannot read
        return None
    areas: list[Area | None] = []
    shape: list[str] = []
    additive = True
    for token in tokens:
        if token.type == "OPERAND" and token.subtype == "RANGE":
            areas.append(_area(token.value, own))
            address = token.value.rsplit("!", 1)[-1].replace("$", "")
            shape.append(("!" if "!" in token.value else "") + address)
            continue
        shape.append(token.value)
        if token.type == "OPERATOR-INFIX":
            additive = additive and len(token.value) == 1 and token.value in "+-"
        elif token.type not in {"OPERATOR-PREFIX", "WHITE-SPACE"}:
            additive = False
    return areas, "".join(shape), additive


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
            for sheet in sheets:
                cached = values_book[sheet.title]
                grid: dict[Key, Any] = {}
                texts: dict[Key, str] = {}
                formulas: dict[Key, str] = {}
                parsed: dict[Key, tuple[list[Area | None], str, bool]] = {}
                for row in sheet.iter_rows():
                    for cell in row:
                        if cell.value is None:
                            continue
                        key = (cell.row, cell.column)
                        grid[key] = cell.value
                        if cell.data_type == "f" and isinstance(cell.value, str):
                            formulas[key] = cell.value
                            found = _operands(cell.value, sheet.title)
                            if found is not None:
                                parsed[key] = found
                            texts[key] = _value_text(cached[cell.coordinate])
                        else:
                            texts[key] = _value_text(cell)
                book.order.append(sheet.title)
                book.grids[sheet.title] = grid
                book.texts[sheet.title] = texts
                book.formulas[sheet.title] = formulas
                book.parsed[sheet.title] = parsed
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
    return text if sheet == own else f"{sheet}!{text}"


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
    return (
        f"{sheet}!{_coordinate(*key)}"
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
    """Each formula cell with its value and the labelled cells it reads."""
    book = _read(raw)
    return _view(book, limit) if book is not None else ""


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


def _stops_short(book: _Book) -> list[Finding]:
    read = _read_cells(book)
    findings: list[Finding] = []
    for sheet in book.order:
        parsed_cells = book.parsed[sheet]
        for key, (areas, _, _) in parsed_cells.items():
            row, column = key
            for area in areas:
                if area is None or area[0] != sheet:
                    continue
                _, left, top, right, bottom = area
                if left == right == column and top < bottom < row:
                    first, last, here = top, bottom, row

                    def at(i: int, c: int = column) -> Key:
                        return (i, c)

                    vertical = True
                elif top == bottom == row and left < right < column:
                    first, last, here = left, right, column

                    def at(i: int, c: int = row) -> Key:
                        return (c, i)

                    vertical = False
                else:
                    continue

                def kept(cell: Key, start: int = last + 1, end: int = here) -> bool:
                    # Read by this formula, or by a formula between the range
                    # and this one (a sub-total).
                    if any(a is not None and _inside(a, sheet, cell) for a in areas):
                        return True
                    return any(
                        any(a is not None and _inside(a, sheet, cell) for a in found[0])
                        for i in range(start, end)
                        if (found := parsed_cells.get(at(i))) is not None
                    )

                left_out: list[Key] = []
                i = last + 1
                while i < here and _constant_number(book, sheet, at(i)):
                    if kept(at(i)):
                        break
                    left_out.append(at(i))
                    i += 1
                if not left_out and vertical and read is not None and first > 2:
                    # The first number of its block, under a label or an empty
                    # cell, with a header above: read by nothing.
                    above = at(first - 1)
                    over = book.grids[sheet].get(at(first - 2))
                    if (
                        _constant_number(book, sheet, above)
                        and not _number(over)
                        and (sheet, *above) not in read
                        and any(
                            _text(book.grids[sheet].get(at(i)))
                            for i in range(first - 2, 0, -1)
                        )
                    ):
                        left_out.append(above)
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
    """The formula right above or below a typed number that totals its column
    over a range reaching it (or stopping right above it)."""
    if sheet not in book.grids or not _constant_number(book, sheet, key):
        return None
    row, column = key
    for neighbour in ((row - 1, column), (row + 1, column)):
        parsed = book.parsed[sheet].get(neighbour)
        if parsed is None:
            continue
        for area in parsed[0]:
            if (
                area is not None
                and area[0] == sheet
                and area[1] == area[3] == column
                and area[2] < area[4]
                and area[2] <= row <= area[4] + 1
                and not area[2] <= neighbour[0] <= area[4]
            ):
                return neighbour
    return None


def _beside_totals(book: _Book) -> list[Finding]:
    findings: list[Finding] = []
    for sheet in book.order:
        for key, (areas, _, additive) in book.parsed[sheet].items():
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
    """Parallel references: per group, the first reference of each sheet read,
    with the formula that reads it and the bounds it reads."""
    groups: dict[tuple[Any, ...], dict[str, Member]] = {}
    for sheet in book.order:
        for key, (areas, shape, _) in book.parsed[sheet].items():
            for position, area in enumerate(areas):
                if area is None or area[0] not in book.grids:
                    continue
                target, left, top, right, bottom = area
                bounds = (left, top, right, bottom)
                member = (sheet, key, *bounds)
                for group in (("in", sheet, key, bounds), ("shape", shape, position)):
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


def _empty_inputs(book: _Book) -> list[Finding]:
    if any(
        _constant_number(book, sheet, key)
        for sheet in book.order
        for key in book.grids[sheet]
    ):
        # A workbook with data to compute with: a month or a line still empty
        # is one to fill in (a tracker), and an empty calculated column is
        # calculation_check's (project_document_tools.py).
        return []
    findings: list[Finding] = []
    for sheet in book.order:
        for key, (areas, _, _) in book.parsed[sheet].items():
            if not areas or any(area is None for area in areas):
                continue
            if all(
                a is not None and a[0] == sheet and a[2] == a[4] == key[0]
                for a in areas
            ):
                # A calculation on its own row: a row left to fill in.
                continue
            if _empty(book, sheet, key, 0, set()) is not True:
                continue
            read = ",".join(
                f"{_reference(a[0], a).replace(':', '_')}:sheet_{a[0]}"
                for a in areas
                if a is not None
            )
            findings.append(
                Finding(
                    EMPTY,
                    sheet,
                    _coordinate(*key),
                    target=read,
                    view=_line(book, sheet, key),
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
    for finding in _stops_short(book) + _beside_totals(book) + parallel:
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
    return list(found.values()) + _empty_inputs(book)
