"""Bounded local spreadsheet formulas with independently computed OOXML caches.

The evaluator covers the arithmetic a person expects from a generated workbook
("pace calculated automatically" is a division): numbers, text, logical
values, cell and range references on the same workbook, the operators
+ - * / ^ & % = <> < > <= >=, parentheses, and a closed list of functions.
Anything else is rejected with a named reason, so the caller can rewrite the
formula instead of guessing. Formulas are parsed first, then evaluated, so IF
and IFERROR only evaluate the branch they return (Excel semantics).

An empty cell is read as Excel reads it: 0 in arithmetic, "" next to text and
with &, FALSE as a condition; SUM, MIN, MAX and COUNT skip it (their result
over no number is 0), and AVERAGE over no number is a division by zero, which
IFERROR catches. Text in a cell that arithmetic needs stays an error.

Text that begins like a number ("1,250" whose notation is unknown, "2 kg",
"12.50" in a header) is never skipped or misread in silence: a sum, a count, a
comparison with a number or arithmetic over it stops the render with
formula_requires_numeric_cells and the cell, and IFERROR does not hide it.

A workbook built by the renderer has one table per sheet that formulas may use,
starting at cell A1 (see table_areas in spreadsheet.py). Every reference of
every formula must stay inside such a table, in the branches IF and IFERROR do
not evaluate too: a reference to a note under the table or beyond its last row
is a miscount, refused with formula_reference_outside_table and the cell that
holds the formula. Cells are named as they are in the file, which is how the
author of the table wrote them.

A sheet prefix follows Excel's grammar: it is read quoted or not and without
case, and written quoted exactly when Excel needs it (needs_quotes,
resolve_sheets). A prefix that names no sheet is refused with that name, the
cell of the formula and the sheets that exist (unknown_sheet_reason).
"""

from __future__ import annotations

from collections.abc import Iterator
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO
import math
from pathlib import Path
import re
from typing import Any
from zipfile import ZipFile, ZIP_DEFLATED
from xml.etree import ElementTree as ET

from openpyxl import load_workbook
from openpyxl.formula import Tokenizer
from openpyxl.formula.tokenizer import TokenizerError
from openpyxl.utils.cell import column_index_from_string, range_boundaries

from .cells import numeric_looking

NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"

FUNCTIONS = (
    "SUM",
    "SUMIF",
    "AVERAGE",
    "MIN",
    "MAX",
    "COUNT",
    "ROUND",
    "ABS",
    "IF",
    "AND",
    "OR",
    "NOT",
    "IFERROR",
    "MATCH",
    "INDEX",
)
# Excel precedence, lowest first. Prefix minus binds tighter than ^ (-2^2 = 4).
BINARY = (
    ("=", "<>", "<", ">", "<=", ">="),
    ("&",),
    ("+", "-"),
    ("*", "/"),
    ("^",),
)


class CellError(ValueError):
    """An evaluation error Excel shows in the cell (#DIV/0!, #VALUE!).

    IFERROR catches these and only these; unsupported syntax is never caught.
    """


class NumericText(str):
    """Cell text that begins like a number, with the cell that holds it."""

    where = ""


def refuse(*values: Any) -> None:
    for value in values:
        if isinstance(value, NumericText):
            raise ValueError("formula_requires_numeric_cells:" + value.where)


OUTSIDE = "formula_reference_outside_table"

# Excel's grid ends at column XFD and row 1048576.
LAST_COLUMN = 16384
LAST_ROW = 1048576
DIGITS = "0123456789"


def _cell_like(name: str) -> bool:
    """Letters then digits that Excel would read as a cell (T1, Q4, ABC12)."""
    letters = name.rstrip(DIGITS)
    digits = name[len(letters) :]
    if not digits or not 1 <= len(letters) <= 3:
        return False
    if not (letters.isascii() and letters.isalpha()):
        return False
    return (
        column_index_from_string(letters.upper()) <= LAST_COLUMN
        and 1 <= int(digits) <= LAST_ROW
    )


def _r1c1_like(name: str) -> bool:
    """R, C, R2, C3, RC or R1C1: a reference in Excel's other notation."""
    rest = name.upper()
    if rest[:1] == "R":
        rest = rest[1:].lstrip(DIGITS)
    if rest[:1] == "C":
        rest = rest[1:].lstrip(DIGITS)
    return bool(name) and not rest


def needs_quotes(name: str) -> bool:
    """Whether a formula must write this sheet name between apostrophes.

    Excel's grammar: a sheet name is written bare only when it starts with a
    letter or an underscore, holds only letters, digits, underscores and
    periods, and cannot be read as something else: a cell (T1, Q4), a
    reference in R1C1 notation (R2C3) or a logical value (TRUE). Anything else
    (a space, a hyphen, an apostrophe, a leading digit as in 2025) is quoted.
    Letters outside ASCII are quoted too: quoting is always valid, so in doubt
    the name is quoted.
    """
    if not name:
        return True
    first = name[0]
    if not (first.isascii() and (first.isalpha() or first == "_")):
        return True
    if any(not (c.isascii() and (c.isalnum() or c in "._")) for c in name):
        return True
    if name.upper() in ("TRUE", "FALSE"):
        return True
    return _cell_like(name) or _r1c1_like(name)


def quote_sheet(name: str) -> str:
    """The sheet name as a formula writes it before the "!"."""
    if not needs_quotes(name):
        return name
    return "'" + name.replace("'", "''") + "'"


def split_sheet(reference: str) -> tuple[str | None, str]:
    """The sheet a reference names (None for its own sheet) and its address.

    'Sales EU'!B2 and 'O''Brien'!B2 name Sales EU and O'Brien; T1!C8 names T1.
    """
    if "!" not in reference:
        return None, reference
    prefix, address = reference.rsplit("!", 1)
    if len(prefix) >= 2 and prefix[0] == prefix[-1] == "'":
        return prefix[1:-1].replace("''", "'"), address
    return prefix, address


class UnknownSheet(ValueError):
    """A sheet prefix that names no sheet of the workbook."""

    def __init__(self, name: str) -> None:
        super().__init__("unknown_formula_sheet")
        self.name = name


def resolve_sheets(formula: str, names: dict[str, str]) -> str:
    """The formula with every sheet prefix written as the sheet's own name.

    names maps each name a sheet is known by, folded with str.casefold (Excel
    compares sheet names without case), to the sheet's title. A prefix is
    read quoted or not (T1!C8, 't1'!C8 and 'T1'!C8 are the same cell) and
    written back quoted exactly when Excel's grammar needs it (needs_quotes):
    a bare T1!C8 is a reference Excel itself refuses. A prefix that names no
    sheet raises UnknownSheet with that name. A formula the tokenizer cannot
    read is returned as it is, for the evaluator to refuse with its reason.
    """
    try:
        tokens = Tokenizer(formula).items
    except Exception:  # noqa: BLE001 - malformed formulas are refused later
        return formula
    changed = False
    for token in tokens:
        if token.type != "OPERAND" or token.subtype != "RANGE":
            continue
        sheet, address = split_sheet(token.value)
        if sheet is None:
            continue
        title = names.get(sheet.casefold())
        if title is None:
            if not token.value.startswith("'") and ":" in sheet:
                # Sheet1:Sheet3!A1 spans sheets, which the evaluator does not.
                raise ValueError("unsupported_formula_reference")
            raise UnknownSheet(sheet)
        written = quote_sheet(title) + "!" + address
        if written != token.value:
            token.value = written
            changed = True
    if not changed:
        return formula
    return "=" + "".join(token.value for token in tokens)


def _segment(text: str, limit: int = 40) -> str:
    """Text as one part of a reason code: ASCII letters, digits and _."""
    safe = "".join(c if c.isascii() and c.isalnum() else "_" for c in text)
    return safe[:limit] or "blank"


def _listing(label: str, names: list[str]) -> str:
    """label_A_B_C when every name fits a reason code as it is, else ""."""
    if not names or any(not (n.isascii() and n.isalnum()) for n in names):
        return ""
    joined = label + "_" + "_".join(names)
    return joined if len(joined) <= 40 else ""


def sheet_code(title: str, position: int) -> str:
    """A sheet as a reason code names it: its title when the title is made of
    ASCII letters, digits and _ only, else its position (1 for the first)."""
    if (
        title
        and len(title) <= 34
        and all(c.isascii() and (c.isalnum() or c == "_") for c in title)
    ):
        return title
    return str(position)


def unknown_sheet_reason(
    name: str, cell: str, sheet: str, titles: list[str], numbered: bool = False
) -> str:
    """unknown_formula_sheet with the name, the cell, its sheet and the sheets.

    The parts are those a reason code carries (letters, digits and _), so the
    writer reads which name is unknown, in which formula (sheet is its
    sheet_code), and which names exist: with numbered, where a sheet's
    number also names it, sheets_1_to_<count>; the titles themselves when
    they fit, else their count.
    """
    parts = [
        "unknown_formula_sheet",
        _segment(name),
        "cell_" + _segment(cell, 34),
        "sheet_" + _segment(sheet, 34),
    ]
    if numbered and len(titles) > 1:
        parts.append(f"sheets_1_to_{len(titles)}")
    named = _listing("named" if numbered else "sheets", titles)
    if named:
        parts.append(named)
    elif not numbered:
        parts.append(f"sheet_count_{len(titles)}")
    return ":".join(parts)


def cache_formulas(
    path: Path,
    extents: dict[str, tuple[int, int]] | None = None,
    tables: dict[str, tuple[int, int]] | None = None,
) -> None:
    """Compute and store every formula result.

    extents gives, per sheet title, the written area as (rows, columns), empty
    cells included: an empty cell is not stored in the file, so the file alone
    understates the area a formula may reference.

    tables gives, per sheet title, the rows (header included) and columns of
    the table that starts at cell A1. When given, a reference outside such a
    table is refused, on a sheet without a table too.
    """
    book = load_workbook(path, data_only=False)
    # Excel compares sheet names without case.
    folded = {title.casefold(): title for title in book.sheetnames}

    def code(sheet: Any) -> str:
        """The sheet as a reason code names it (sheet_code)."""
        return sheet_code(sheet.title, book.sheetnames.index(sheet.title) + 1)

    values: dict[tuple[str, str], Any] = {}
    active: set[tuple[str, str]] = set()

    def number(value: Any) -> float:
        if value is None:
            return 0.0
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            refuse(value)
            raise CellError("formula_requires_numeric_cells")
        return float(value)

    def arithmetic(value: Any) -> float:
        # Logical results take part in arithmetic as 1 and 0, as in Excel.
        if isinstance(value, bool):
            return 1.0 if value else 0.0
        return number(value)

    def logical(value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if value is None:
            return False
        if isinstance(value, (int, float)):
            return value != 0
        raise CellError("formula_requires_logical_value")

    def text(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, bool):
            return "TRUE" if value else "FALSE"
        if isinstance(value, float):
            return format(value, ".15g")
        return str(value)

    def compare(operator: str, left: Any, right: Any) -> bool:
        # Excel orders numbers before text before logical values; an empty
        # cell is 0 next to a number, "" next to text and FALSE next to a
        # logical value.
        def blank(other: Any) -> Any:
            if isinstance(other, bool):
                return False
            return "" if isinstance(other, str) else 0.0

        if left is None:
            left = blank(right)
        if right is None:
            right = blank(left)
        if not isinstance(left, str) or not isinstance(right, str):
            # "1,250" > 1000 is not a comparison of numbers.
            refuse(left, right)

        def rank(value: Any) -> int:
            return 2 if isinstance(value, bool) else 1 if isinstance(value, str) else 0

        if rank(left) != rank(right):
            a: Any = rank(left)
            b: Any = rank(right)
        elif isinstance(left, str):
            a, b = left.casefold(), right.casefold()
        else:
            a, b = left, right
        return bool(
            {
                "=": a == b,
                "<>": a != b,
                "<": a < b,
                ">": a > b,
                "<=": a <= b,
                ">=": a >= b,
            }[operator]
        )

    def cell_value(sheet: Any, coordinate: str) -> Any:
        cell = sheet[coordinate]
        if cell.data_type != "f":
            return marked(sheet, coordinate, cell.value)
        key = (sheet.title, coordinate)
        if key in active or len(active) >= 50:
            raise ValueError("circular_or_deep_formula")
        if key not in values:
            active.add(key)
            try:
                values[key] = evaluate(sheet, cell.value)
            except UnknownSheet as error:
                raise ValueError(
                    unknown_sheet_reason(
                        error.name, coordinate, code(sheet), book.sheetnames
                    )
                ) from None
            except ValueError as error:
                if str(error).startswith(OUTSIDE):
                    # Named with the cell that holds the formula to correct,
                    # then the reference that falls outside and where the
                    # table it points to ends: a writer who miscounted the rows
                    # of another sheet's table could not see which reference
                    # was wrong nor by how much (staging 357, a yearly summary
                    # of twelve monthly sheets refused until the time ran out).
                    raise ValueError(
                        f"{OUTSIDE}:{coordinate}:sheet_{code(sheet)}"
                        + str(error)[len(OUTSIDE) :]
                    ) from None
                raise
            active.remove(key)
        return marked(sheet, coordinate, values[key])

    def marked(sheet: Any, coordinate: str, value: Any) -> Any:
        if isinstance(value, str) and numeric_looking(value):
            value = NumericText(value)
            value.where = f"{coordinate}:sheet_{code(sheet)}"
        return value

    def area(sheet: Any, text: str) -> tuple[Any, int, int, int, int]:
        """The sheet a reference names and its bounds: left, top, right, bottom."""
        title, text = split_sheet(text)
        if title is not None:
            if title.casefold() not in folded:
                raise UnknownSheet(title)
            sheet = book[folded[title.casefold()]]
        if not re.fullmatch(
            r"\$?[A-Z]{1,3}\$?[1-9][0-9]{0,4}(?::\$?[A-Z]{1,3}\$?[1-9][0-9]{0,4})?",
            text,
        ):
            raise ValueError("unsupported_formula_reference")
        left, top, right, bottom = range_boundaries(text)
        if left is None or top is None or right is None or bottom is None:
            raise ValueError("unsupported_formula_reference")
        if tables is not None:
            rows, columns = tables.get(sheet.title, (0, 0))
            if max(left, right) > columns or max(top, bottom) > rows:
                from openpyxl.utils import get_column_letter

                last = (
                    f"{get_column_letter(columns)}{rows}"
                    if rows and columns
                    else "none"
                )
                raise ValueError(
                    f"{OUTSIDE}:refers_to:{text.replace(':', '_')}:sheet_{code(sheet)}"
                    f":table_ends_at:{last}"
                )
        return sheet, left, top, right, bottom

    def reference(sheet: Any, text: str) -> list[Any]:
        sheet, left, top, right, bottom = area(sheet, text)
        rows, columns = (extents or {}).get(sheet.title, (0, 0))
        if (
            right > max(columns, sheet.max_column)
            or bottom > max(rows, sheet.max_row)
            or (right - left + 1) * (bottom - top + 1) > 10000
        ):
            raise ValueError("formula_range_limit")
        return [
            cell_value(sheet, cell.coordinate)
            for row in sheet.iter_rows(
                min_row=top, max_row=bottom, min_col=left, max_col=right
            )
            for cell in row
        ]

    def parse(formula: str) -> tuple[Any, ...]:
        """Tokens to a small tree; nothing is evaluated here."""
        try:
            read = Tokenizer(formula).items
        except TokenizerError:
            # A quote or a bracket left open: refused like any other formula it
            # can not read, with the reason the model can act on.
            raise ValueError("unsupported_formula") from None
        tokens = [t for t in read if t.type != "WHITE-SPACE"]
        if len(tokens) > 200:
            raise ValueError("formula_size_limit")
        position = 0

        def peek() -> Any:
            return tokens[position] if position < len(tokens) else None

        def binary(level: int) -> tuple[Any, ...]:
            nonlocal position
            if level == len(BINARY):
                return prefix()
            node = binary(level + 1)
            while True:
                token = peek()
                if (
                    token is None
                    or token.type != "OPERATOR-INFIX"
                    or token.value not in BINARY[level]
                ):
                    return node
                position += 1
                node = ("op", token.value, node, binary(level + 1))

        def prefix() -> tuple[Any, ...]:
            nonlocal position
            token = peek()
            if token is not None and token.type == "OPERATOR-PREFIX":
                position += 1
                if token.value not in "+-":
                    raise ValueError("unsupported_formula")
                return ("neg", prefix()) if token.value == "-" else prefix()
            return postfix()

        def postfix() -> tuple[Any, ...]:
            nonlocal position
            node = primary()
            while (token := peek()) is not None and token.type == "OPERATOR-POSTFIX":
                if token.value != "%":
                    raise ValueError("unsupported_formula")
                position += 1
                node = ("percent", node)
            return node

        def primary() -> tuple[Any, ...]:
            nonlocal position
            token = peek()
            if token is None:
                raise ValueError("incomplete_formula")
            position += 1
            if token.type == "OPERAND":
                if token.subtype == "NUMBER":
                    return ("value", float(token.value))
                if token.subtype == "TEXT":
                    return ("value", token.value[1:-1].replace('""', '"'))
                if token.subtype == "LOGICAL":
                    return ("value", token.value.upper() == "TRUE")
                if token.subtype == "RANGE":
                    return ("range", token.value)
                raise ValueError("unsupported_formula")
            if token.type == "PAREN" and token.subtype == "OPEN":
                node = binary(0)
                closing = peek()
                if (
                    closing is None
                    or closing.type != "PAREN"
                    or closing.subtype != "CLOSE"
                ):
                    raise ValueError("unsupported_formula")
                position += 1
                return node
            if token.type == "FUNC" and token.subtype == "OPEN":
                name = token.value[:-1].upper()
                if name not in FUNCTIONS:
                    # Named, so the writer knows which function to replace.
                    raise ValueError("unsupported_formula_function:" + _segment(name))
                args: list[tuple[Any, ...]] = []
                closing = peek()
                if not (
                    closing is not None
                    and closing.type == "FUNC"
                    and closing.subtype == "CLOSE"
                ):
                    args.append(binary(0))
                    while (separator := peek()) is not None and (
                        separator.type == "SEP" and separator.subtype == "ARG"
                    ):
                        position += 1
                        args.append(binary(0))
                closing = peek()
                if (
                    closing is None
                    or closing.type != "FUNC"
                    or closing.subtype != "CLOSE"
                ):
                    raise ValueError("unsupported_formula")
                position += 1
                return ("call", name, tuple(args))
            raise ValueError("unsupported_formula")

        tree = binary(0)
        if position != len(tokens):
            raise ValueError("unsupported_formula")
        return tree

    def references(node: tuple[Any, ...]) -> Iterator[str]:
        """Every reference of a parsed formula, evaluated or not."""
        if node[0] == "range":
            yield node[1]
        elif node[0] in ("neg", "percent"):
            yield from references(node[1])
        elif node[0] == "op":
            yield from references(node[2])
            yield from references(node[3])
        elif node[0] == "call":
            for arg in node[2]:
                yield from references(arg)

    def values_of(sheet: Any, node: tuple[Any, ...]) -> list[Any]:
        """A range argument yields its cells; any other argument one value."""
        if node[0] == "range":
            return reference(sheet, node[1])
        return [scalar(sheet, node)]

    def scalar(sheet: Any, node: tuple[Any, ...]) -> Any:
        kind = node[0]
        if kind == "value":
            return node[1]
        if kind == "range":
            cells = reference(sheet, node[1])
            if len(cells) != 1:
                raise ValueError("formula_range_needs_single_cell")
            return cells[0]
        if kind == "neg":
            return -arithmetic(scalar(sheet, node[1]))
        if kind == "percent":
            return arithmetic(scalar(sheet, node[1])) / 100
        if kind == "op":
            operator, left, right = (
                node[1],
                scalar(sheet, node[2]),
                scalar(sheet, node[3]),
            )
            if operator == "&":
                return text(left) + text(right)
            if operator in BINARY[0]:
                return compare(operator, left, right)
            a, b = arithmetic(left), arithmetic(right)
            if operator == "+":
                return a + b
            if operator == "-":
                return a - b
            if operator == "*":
                return a * b
            if operator == "/":
                if b == 0:
                    raise CellError("formula_division_by_zero")
                return a / b
            try:
                result = a**b
            except (OverflowError, ZeroDivisionError):
                raise CellError("nonfinite_formula") from None
            if isinstance(result, complex):
                raise CellError("nonfinite_formula")
            return result
        return function(sheet, node[1], node[2])

    def function(sheet: Any, name: str, args: tuple[tuple[Any, ...], ...]) -> Any:
        def arity(low: int, high: int) -> None:
            if not low <= len(args) <= high:
                raise ValueError("formula_argument_count")

        def numbers() -> list[float]:
            # Ranges skip text, logical values and empty cells, like Excel;
            # text that begins like a number is refused, never skipped.
            found: list[float] = []
            for arg in args:
                for value in values_of(sheet, arg):
                    refuse(value)
                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                        found.append(float(value))
            return found

        if name == "IF":
            arity(2, 3)
            if logical(scalar(sheet, args[0])):
                return scalar(sheet, args[1])
            return scalar(sheet, args[2]) if len(args) == 3 else False
        if name == "IFERROR":
            arity(2, 2)
            try:
                return scalar(sheet, args[0])
            except CellError:
                return scalar(sheet, args[1])
        if name in {"AND", "OR"}:
            arity(1, 30)
            flags = [
                logical(value)
                for arg in args
                for value in values_of(sheet, arg)
                if value is not None and not isinstance(value, str)
            ]
            if not flags:
                raise CellError("formula_requires_logical_value")
            return all(flags) if name == "AND" else any(flags)
        if name == "NOT":
            arity(1, 1)
            return not logical(scalar(sheet, args[0]))
        if name == "ABS":
            arity(1, 1)
            return abs(arithmetic(scalar(sheet, args[0])))
        if name == "ROUND":
            arity(2, 2)
            value = arithmetic(scalar(sheet, args[0]))
            digits = arithmetic(scalar(sheet, args[1]))
            if not math.isfinite(value) or not -15 <= digits <= 15:
                raise CellError("nonfinite_formula")
            # Half away from zero, as in Excel (Python's round is half to even).
            step = Decimal(1).scaleb(-int(digits))
            return float(Decimal(repr(value)).quantize(step, rounding=ROUND_HALF_UP))
        if name == "MATCH":
            return position_of(sheet, args)
        if name == "INDEX":
            return cell_of(sheet, args)
        if name == "SUMIF":
            if len(args) not in (2, 3):
                raise ValueError("formula_argument_count")
            criteria = values_of(sheet, args[0])
            criterion_values = values_of(sheet, args[1])
            if len(criterion_values) != 1:
                raise ValueError("unsupported_sumif_criteria")
            criterion = criterion_values[0]
            amounts = values_of(sheet, args[2]) if len(args) == 3 else criteria
            if len(criteria) != len(amounts) or (
                isinstance(criterion, str) and any(c in criterion for c in "*?~<>=!")
            ):
                raise ValueError("unsupported_sumif_criteria")

            def meets(value: Any) -> bool:
                # An empty criteria cell matches no criterion. A number cell is
                # compared as a number: 12.5 typed "12.50" meets "12.50".
                if value is None:
                    return False
                if (
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and not isinstance(criterion, bool)
                ):
                    try:
                        return float(criterion) == value
                    except (TypeError, ValueError):
                        return False
                return str(value).casefold() == str(criterion).casefold()

            return sum(
                number(v) for c, v in zip(criteria, amounts, strict=True) if meets(c)
            )
        arity(1, 30)
        found = numbers()
        if name == "SUM":
            return sum(found)
        if name == "COUNT":
            return float(len(found))
        if name == "AVERAGE":
            if not found:
                raise CellError("formula_division_by_zero")
            return sum(found) / len(found)
        if name == "MIN":
            return min(found, default=0.0)
        return max(found, default=0.0)

    def lookup_range(sheet: Any, node: tuple[Any, ...]) -> tuple[int, int]:
        """The width and height of the range a lookup reads."""
        if node[0] != "range":
            raise ValueError("formula_lookup_needs_range")
        _, left, top, right, bottom = area(sheet, node[1])
        return right - left + 1, bottom - top + 1

    def position_of(sheet: Any, args: tuple[tuple[Any, ...], ...]) -> float:
        """MATCH(value, range, 0): the position of the first equal cell.

        Only exact matching (match_type 0) is computed: the other types assume
        a sorted range, which nothing here proves. Text is compared without
        case and without wildcards, a number with numbers; a value absent from
        the range is #N/A, which IFERROR catches.
        """
        if not 2 <= len(args) <= 3:
            raise ValueError("formula_argument_count")
        if len(args) == 2 or arithmetic(scalar(sheet, args[2])) != 0:
            raise ValueError("unsupported_formula_match_type")
        width, height = lookup_range(sheet, args[1])
        if width > 1 and height > 1:
            raise ValueError("formula_lookup_needs_one_row_or_column")
        wanted = scalar(sheet, args[0])
        if isinstance(wanted, str) and any(c in wanted for c in "*?~"):
            raise ValueError("unsupported_formula_wildcard")
        for position, value in enumerate(reference(sheet, args[1][1]), 1):
            if wanted is None or value is None:
                continue
            if isinstance(wanted, bool) or isinstance(value, bool):
                if isinstance(wanted, bool) and isinstance(value, bool):
                    if wanted == value:
                        return float(position)
                continue
            if isinstance(wanted, str) and isinstance(value, str):
                if wanted.casefold() == value.casefold():
                    return float(position)
                continue
            if isinstance(wanted, str) or isinstance(value, str):
                # A number looked up among text that begins like a number.
                refuse(wanted, value)
                continue
            if float(wanted) == float(value):
                return float(position)
        raise CellError("formula_value_not_found")

    def cell_of(sheet: Any, args: tuple[tuple[Any, ...], ...]) -> Any:
        """INDEX(range, row, column): the value of one cell of the range.

        On a range of one row, INDEX(range, n) is its nth cell, as in Excel.
        A row or column 0 (a whole line) is not a single value and is refused;
        a position outside the range is #REF!, which IFERROR catches.
        """
        if not 2 <= len(args) <= 3:
            raise ValueError("formula_argument_count")
        width, height = lookup_range(sheet, args[0])
        positions = [arithmetic(scalar(sheet, arg)) for arg in args[1:]]
        if not all(math.isfinite(p) for p in positions):
            raise CellError("nonfinite_formula")
        if len(positions) == 1:
            if width > 1 and height > 1:
                raise ValueError("formula_index_needs_column")
            positions = [1.0, positions[0]] if height == 1 else [positions[0], 1.0]
        row, column = (int(p) for p in positions)
        if row == 0 or column == 0:
            raise ValueError("unsupported_formula_index")
        if not (1 <= row <= height and 1 <= column <= width):
            raise CellError("formula_index_out_of_range")
        cells = reference(sheet, args[0][1])
        return cells[(row - 1) * width + column - 1]

    def evaluate(sheet: Any, formula: str) -> Any:
        tree = parse(formula)
        for text in references(tree):
            # Also where IF or IFERROR would not look today: the branch is
            # evaluated once the sheet is filled in.
            area(sheet, text)
        result = scalar(sheet, tree)
        if result is None:
            # "=B2" on an empty cell shows 0.
            return 0.0
        if isinstance(result, bool):
            return result
        if isinstance(result, str):
            return str(result)
        value = float(result)
        if not math.isfinite(value):
            raise ValueError("nonfinite_formula")
        # The negation of an empty cell is 0, never a stored "-0.0".
        return value + 0.0

    try:
        for sheet in book:
            for row in sheet:
                for cell in row:
                    if cell.data_type == "f":
                        cell_value(sheet, cell.coordinate)
        output = BytesIO()
        with ZipFile(path) as source, ZipFile(output, "w", ZIP_DEFLATED) as target:
            for name in source.namelist():
                raw = source.read(name)
                match = re.fullmatch(r"xl/worksheets/sheet([0-9]+)\.xml", name)
                if match:
                    sheet = book.worksheets[int(match[1]) - 1]
                    root = ET.fromstring(raw)
                    for xml_cell in root.iter(NS + "c"):
                        key = (sheet.title, xml_cell.attrib["r"])
                        if key in values:
                            xml_value = xml_cell.find(NS + "v")
                            if xml_value is None:
                                xml_value = ET.SubElement(xml_cell, NS + "v")
                            cached = values[key]
                            if isinstance(cached, bool):
                                xml_cell.set("t", "b")
                                xml_value.text = "1" if cached else "0"
                            elif isinstance(cached, str):
                                xml_cell.set("t", "str")
                                xml_value.text = cached
                            else:
                                xml_cell.attrib.pop("t", None)
                                xml_value.text = repr(cached)
                    raw = ET.tostring(root, encoding="utf-8", xml_declaration=True)
                target.writestr(name, raw)
        path.write_bytes(output.getvalue())
        reopened = load_workbook(path, data_only=True)
        try:
            for (sheet_name, coordinate), value in values.items():
                found = reopened[sheet_name][coordinate].value
                if isinstance(value, str) and found is None:
                    found = ""
                if found != value or type(found) is not type(value):
                    if not (
                        isinstance(value, float)
                        and isinstance(found, (int, float))
                        and not isinstance(found, bool)
                        and found == value
                    ):
                        raise ValueError("formula_cache_verification_failed")
        finally:
            reopened.close()
    finally:
        book.close()
