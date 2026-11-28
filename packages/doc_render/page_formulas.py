"""Formats without a calculation engine show a formula's value, never its text.

A Word document asked for a table "with a total row holding the exact sum" was
delivered with the text "=SUM(B2:B4)" in its total cell (staging -220, 3 of 12
documents): Word, a PDF or a slide does not evaluate cell text, so the reader
saw the formula. Before such a format is built, every formula cell of a table
is computed by the workbook evaluator (formulas.py) over that table alone, laid
out as a workbook lays it out, and its value replaces the formula. A formula
the evaluator refuses stops the render with the evaluator's reason, so the
repair path rewrites the table. Workbooks keep their formulas.
"""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

from openpyxl import load_workbook

from .schema import Content, Section, Table


def _has_formula(table: Table) -> bool:
    return any(cell.startswith("=") for row in table.rows for cell in row)


def _decimals(column: list[str]) -> tuple[int, str]:
    """Decimal places (one or two) and separator the other numbers of a column use."""
    places, separator = 0, "."
    for text in column:
        for mark in (",", "."):
            head, found, tail = text.strip().rpartition(mark)
            if (
                found
                and head
                and tail.isdigit()
                and 1 <= len(tail) <= 2
                and len(tail) > places
            ):
                places, separator = len(tail), mark
    return places, separator


def _shown(value: object, column: list[str]) -> str:
    """A computed value written like the numbers of its column."""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        places, separator = _decimals(column)
        if value.is_integer() and places == 0:
            return str(int(value))
        return f"{value:.{places or 2}f}".replace(".", separator)
    return "" if value is None else str(value)


def _values(table: Table, folder: Path) -> list[str]:
    """The computed values of the table's formula cells, row by row."""
    from .renderer import build_workbook

    one = Content(title="Table", sections=(Section(heading="Table", tables=(table,)),))
    path = folder / "table.xlsx"
    build_workbook(one, path, folder)
    formulas = load_workbook(path, data_only=False)
    values = load_workbook(path, data_only=True)
    found: list[str] = []
    for sheet in formulas:
        cached = values[sheet.title]
        for row in sheet.iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    found.append(cached[cell.coordinate].value)
    return found


def computed(content: Content) -> Content:
    """The content with every table formula replaced by its value (non-workbook formats)."""
    if not any(_has_formula(t) for s in content.sections for t in s.tables):
        return content
    sections = []
    with TemporaryDirectory(prefix="page-formulas-") as temporary:
        folder = Path(temporary)
        for section in content.sections:
            tables = []
            for table in section.tables:
                if not _has_formula(table):
                    tables.append(table)
                    continue
                values = iter(_values(table, folder))
                rows = []
                for row in table.rows:
                    cells = []
                    for index, cell in enumerate(row):
                        if cell.startswith("="):
                            column = [
                                r[index]
                                for r in table.rows
                                if index < len(r) and not r[index].startswith("=")
                            ]
                            cells.append(_shown(next(values), column))
                        else:
                            cells.append(cell)
                    rows.append(tuple(cells))
                tables.append(
                    table.model_copy(update={"rows": tuple(rows), "formulas": False})
                )
            sections.append(section.model_copy(update={"tables": tuple(tables)}))
    return content.model_copy(update={"sections": tuple(sections)})
