"""Bind table summaries to written data and check publication against source rows."""

from collections import Counter
from decimal import Decimal, InvalidOperation
from io import BytesIO
import math
import re
from typing import Any

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import column_index_from_string

from .schema import Content

# An optional sheet prefix, bare or quoted ('Sales EU'!, 'O''Brien'!).
SHEET = r"(?:(?:'(?:[^']|'')+'|[A-Za-z0-9_.]+)!)?"
SUMIF = re.compile(
    rf'^=SUMIF\({SHEET}\$?([A-Z]+)\$?\d+:\$?\1\$?\d+,\s*"([^"]+)",\s*{SHEET}\$?([A-Z]+)\$?\d+:\$?\3\$?\d+\)$',
    re.I,
)
SUM = re.compile(rf"^=SUM\({SHEET}\$?([A-Z]+)\$?(\d+):\$?\1\$?(\d+)\)$", re.I)


CELL = r"\$?([A-Z]{1,3})\$?([0-9]{1,5})"
# A total keeps the unit of what it adds up: one range in SUM, AVERAGE, MIN or
# MAX, the amounts of a SUMIF, or cells added and subtracted.
TOTAL = re.compile(
    rf"=(?:(?:SUM|AVERAGE|MIN|MAX)\(|SUMIF\([^,()]+,[^,()]+,){CELL}:{CELL}\)", re.I
)
TERMS = re.compile(rf"={CELL}(?:[+-]{CELL})+", re.I)


def total_formats(
    typed: dict[str, tuple[float, str]], computed: dict[str, str]
) -> dict[str, str]:
    """The number format of each total, taken from the cells it adds up.

    typed gives the value and format of each number cell, computed the formula
    of each formula cell. Twelve months typed "1 250,00 €" give a total shown
    the same way; cells of different kinds give no format.
    """
    sources: dict[str, list[str]] = {}
    for coordinate, formula in computed.items():
        match = TOTAL.fullmatch(formula)
        if match:
            left, right = sorted(
                (column_index_from_string(match[1]), column_index_from_string(match[3]))
            )
            top, bottom = sorted((int(match[2]), int(match[4])))
            if (right - left + 1) * (bottom - top + 1) <= 10000:
                sources[coordinate] = [
                    f"{get_column_letter(column)}{row}"
                    for row in range(top, bottom + 1)
                    for column in range(left, right + 1)
                ]
        elif TERMS.fullmatch(formula):
            sources[coordinate] = [
                (column + row).upper()
                for column, row in re.findall(CELL, formula, re.I)
            ]
    found: dict[str, str] = {}
    for _ in range(3):
        # A total of totals is settled once its own cells are.
        for coordinate, cells in sources.items():
            if coordinate in found:
                continue
            if any(cell in sources and cell not in found for cell in cells):
                continue
            formats = [typed[cell][1] for cell in cells if cell in typed]
            formats += [found[cell] for cell in cells if cell in found]
            kinds = {shown.replace("#,##0", "0") for shown in formats}
            if len(kinds) != 1 or "General" in kinds:
                found[coordinate] = "General"
                continue
            # Amounts under a thousand show no preference: digits are grouped
            # unless a larger amount was typed without grouping.
            ungrouped = any(
                abs(typed[cell][0]) >= 1000 and "#,##0" not in typed[cell][1]
                for cell in cells
                if cell in typed
            ) or any("#,##0" not in found[cell] for cell in cells if cell in found)
            kind = kinds.pop()
            found[coordinate] = kind if ungrouped else kind.replace("0", "#,##0", 1)
    return {cell: shown for cell, shown in found.items() if shown != "General"}


# One SUM, AVERAGE, MIN or MAX over one range, and nothing else.
AGGREGATE = re.compile(rf"=(?:SUM|AVERAGE|MIN|MAX)\({CELL}:{CELL}\)", re.I)


# Excel refuses these in a sheet name; a name has at most 31 characters, and
# History is reserved.
SHEET_FORBIDDEN = ":\\/?*[]"
SHEET_CHARACTERS = 31
RESERVED_SHEET = "history"


def section_label(section: Any) -> str:
    """The name a section is shown by: its sub-heading, else its heading."""
    from .cells import shown

    if isinstance(section, dict):
        texts = (section.get("subheading"), section.get("heading"))
    else:
        texts = (section.subheading, section.heading)
    for text in texts:
        label = " ".join(shown(text).split()) if text else ""
        if label:
            return label
    return ""


def sheet_titles(sections: Any) -> list[str]:
    """The tab of each section's sheet: its label, made a valid Excel name.

    A person who opens the workbook finds each sheet under the heading they
    read (an independent tester, 2026-12-25: "tabs are numbered 1..N
    although the labels exist"). Excel's rules: the characters : \\ / ? * [ ]
    become spaces, no apostrophe at either end, at most 31 characters (cut
    between words when there are words), never empty (the section's number then), never History, and no two names equal
    without case: a later one takes " (2)", " (3)"... within 31 characters.
    """
    titles: list[str] = []
    taken: set[str] = set()
    for index, section in enumerate(sections, 1):
        label = "".join(
            " " if c in SHEET_FORBIDDEN or not c.isprintable() else c
            for c in section_label(section)
        )
        base = " ".join(label.split()).strip("'").strip()
        if len(base) > SHEET_CHARACTERS:
            # Cut between words when the label has any.
            cut = base[:SHEET_CHARACTERS]
            base = cut.rsplit(" ", 1)[0] if " " in cut else cut
        base = base.rstrip().rstrip("'").rstrip() or str(index)
        title, copy = base, 1
        while title.casefold() in taken or title.casefold() == RESERVED_SHEET:
            copy += 1
            suffix = f" ({copy})"
            title = base[: SHEET_CHARACTERS - len(suffix)].rstrip() + suffix
        taken.add(title.casefold())
        titles.append(title)
    return titles


def table_areas(content: Content) -> dict[str, tuple[int, int]]:
    """Per sheet title, the rows (header included) and columns of its table.

    The contract of a workbook: the first table of a section starts at cell A1
    of its sheet, header in row 1 and first data row in row 2, so a reference
    written by the author of the table is the reference in the file. Only that
    table holds formulas, and a formula refers to cells of such a table (its
    own, or the one of a numbered sheet): the position of anything else on a
    sheet depends on the texts written around it. A later table of a section
    that holds a formula (a cell that starts with "=", whether or not the
    table was flagged) is refused with its sheet.
    """
    from .formulas import sheet_code

    areas: dict[str, tuple[int, int]] = {}
    titles = sheet_titles(content.sections)
    for index, section in enumerate(content.sections, 1):
        title = titles[index - 1]
        for position, table in enumerate(section.tables):
            if position == 0:
                areas[title] = (1 + len(table.rows), len(table.headers))
            elif table.holds_formulas():
                raise ValueError(
                    f"formula_table_not_first:sheet_{sheet_code(title, index)}"
                )
    return areas


def total_findings(raw: bytes, areas: dict[str, tuple[int, int]]) -> list[str]:
    """Totals of a rendered workbook whose range is probably not the one meant.

    A total is one SUM, AVERAGE, MIN or MAX over a range of its own column,
    written under that range. Two findings, each with the cell and its sheet:
    total_includes_header when the range starts on the header row, and
    total_stops_early when a cell that is not a formula lies between the end
    of the range and the total (a row of the column that the total leaves
    out). Publication does not refuse them: a header is text, which a sum
    skips, and a total of the first rows only can be meant. They let a test
    prove what the totals of a rendered file add up.
    """
    book = load_workbook(BytesIO(raw), data_only=False)
    try:
        findings: list[str] = []
        for sheet in book:
            rows, columns = areas.get(sheet.title, (0, 0))
            if not rows:
                continue
            for row in range(2, rows + 1):
                for column in range(1, columns + 1):
                    cell = sheet.cell(row, column)
                    if cell.data_type != "f":
                        continue
                    match = AGGREGATE.fullmatch(str(cell.value))
                    if (
                        match is None
                        or match[1].upper() != match[3].upper()
                        or column_index_from_string(match[1].upper()) != column
                    ):
                        continue
                    top, bottom = sorted((int(match[2]), int(match[4])))
                    if bottom >= row:
                        continue
                    where = f"{cell.coordinate}:sheet_{sheet.title}"
                    if top <= 1:
                        findings.append("total_includes_header:" + where)
                    if any(
                        sheet.cell(between, column).data_type != "f"
                        for between in range(bottom + 1, row)
                    ):
                        findings.append("total_stops_early:" + where)
        return findings
    finally:
        book.close()


def sheet_names(sections: list[dict[str, Any]], titles: list[str]) -> dict[str, str]:
    """Every name a sheet of the workbook is known by, folded, to its tab.

    A formula may name a sheet by its tab (sheet_titles), by its section's
    heading or sub-heading as written (a heading Excel could not keep whole,
    one too long or holding a /, keeps working), or by its number, as earlier
    workbooks did (=2!B2). Names are folded with str.casefold, as Excel
    compares sheet names without case. A tab wins over a heading, a heading
    over a number; a heading shared by several sections names the one with a
    table when only one has one, and otherwise no sheet.
    """
    from .cells import shown

    names = {title.casefold(): title for title in titles}
    known: dict[str, set[int]] = {}
    for index, section in enumerate(sections):
        for text in (section.get("heading"), section.get("subheading")):
            name = " ".join(shown(text).split()).casefold() if text else ""
            if name:
                known.setdefault(name, set()).add(index)
    for name, indexes in known.items():
        if name in names:
            continue
        if len(indexes) > 1:
            indexes = {i for i in indexes if sections[i].get("tables")}
        if len(indexes) == 1:
            names[name] = titles[indexes.pop()]
    for index, title in enumerate(titles, 1):
        names.setdefault(str(index), title)
    return names


def bind_sheet_names(sections: list[dict[str, Any]], titles: list[str]) -> None:
    """Write every sheet prefix of every formula as its sheet's tab, quoted
    when Excel needs it (formulas.resolve_sheets), in place.

    The file then holds references Excel reads (='Q1 2025'!B2 for =2!B2 or
    ='q1 2025'!B2), and the formula the verifier expects is the one written.
    A prefix that names no sheet is refused with that name, the cell, its
    sheet and the sheets that exist.
    """
    from .formulas import UnknownSheet, resolve_sheets, sheet_code, unknown_sheet_reason

    names = sheet_names(sections, titles)
    for index, section in enumerate(sections, 1):
        # Formulas live in the first table of a section (see table_areas).
        for table in section["tables"][:1]:
            rows = []
            for row_index, row in enumerate(table["rows"], 2):
                cells = []
                for column, cell in enumerate(row, 1):
                    if cell.startswith("="):
                        try:
                            cell = resolve_sheets(cell, names)
                        except UnknownSheet as error:
                            raise ValueError(
                                unknown_sheet_reason(
                                    error.name,
                                    f"{get_column_letter(column)}{row_index}",
                                    sheet_code(titles[index - 1], index),
                                    titles,
                                    numbered=True,
                                )
                            ) from None
                    cells.append(cell)
                rows.append(tuple(cells))
            table["rows"] = tuple(rows)


def bind_summaries(content: Content) -> Content:
    value = content.model_dump()
    bind_sheet_names(value["sections"], sheet_titles(content.sections))
    for section in value["sections"]:
        # Formulas live in the first table of a section, which starts at A1:
        # its data rows start at row 2 (see table_areas).
        for table in section["tables"][:1]:
            rows = table["rows"]
            start = 2
            data = []
            for row in rows:
                if any(cell.startswith("=") for cell in row):
                    break
                data.append(row)
            end = start + len(data) - 1
            if data:
                replacements: dict[str, str] = {}
                for row in rows[len(data) :]:
                    for cell in row:
                        match = SUMIF.fullmatch(cell)
                        if (
                            match
                            and "!" not in cell
                            and max(
                                column_index_from_string(match[1]),
                                column_index_from_string(match[3]),
                            )
                            <= len(table["headers"])
                        ):
                            replacements[cell] = (
                                f'=SUMIF({match[1]}{start}:{match[1]}{end},"{match[2]}",{match[3]}{start}:{match[3]}{end})'
                            )
                # A range with exactly the data-row count is a table aggregate.
                # SUM over summary cells or explicit subsets remains unchanged.
                for row in rows[len(data) :]:
                    for cell in row:
                        match = SUM.fullmatch(cell)
                        if (
                            match
                            and "!" not in cell
                            and int(match[3]) - int(match[2]) + 1 == len(data)
                            and int(match[2]) < start + len(data)
                        ):
                            replacements[cell] = (
                                f"=SUM({match[1]}{start}:{match[1]}{end})"
                            )
                table["rows"] = tuple(
                    tuple(replacements.get(cell, cell) for cell in row) for row in rows
                )
    return Content.model_validate(value)


def scalar(value: Any) -> str:
    text = str(value if value is not None else "").strip()
    try:
        number = Decimal(text)
        if number.is_finite():
            return str(number.normalize())
    except InvalidOperation:
        pass
    return text


def validate_sources(raw: bytes, selections: list[list[dict[str, Any]]]) -> None:
    """No source row may disappear; cached category totals use source amounts."""
    if not selections:
        return
    source_rows: list[tuple[str, ...]] = []
    for segments in selections:
        rows: dict[tuple[str, int], dict[int, str]] = {}
        for segment in segments:
            locator = segment["locator"]
            match = re.fullmatch(r"([A-Z]+)([0-9]+)", locator.get("cell", ""))
            if match:
                rows.setdefault((locator["sheet"], int(match[2])), {})[
                    column_index_from_string(match[1])
                ] = scalar(segment["text"])
        for cells in rows.values():
            source_row = tuple(
                cells.get(col, "") for col in range(min(cells), max(cells) + 1)
            )
            if any(
                re.fullmatch(r"-?\d+(?:\.\d+)?(?:E[+-]?\d+)?", cell)
                for cell in source_row
            ):
                source_rows.append(source_row)
    if not source_rows:
        raise ValueError("spreadsheet_source_mismatch:no_numeric_source_rows")
    formulas = load_workbook(BytesIO(raw), data_only=False)
    cached = load_workbook(BytesIO(raw), data_only=True)
    try:
        actual = Counter(
            tuple(scalar(cell.value) for cell in row)
            for sheet in formulas
            for row in sheet
            if not any(cell.data_type == "f" for cell in row)
        )
        required = Counter(source_rows)
        if required - actual:
            raise ValueError("spreadsheet_source_mismatch:missing_rows")
        for sheet in formulas:
            for row in sheet:
                for cell in row:
                    if cell.data_type != "f":
                        continue
                    match = SUMIF.fullmatch(str(cell.value))
                    if not match:
                        if "SUMIF(" in str(cell.value).upper():
                            raise ValueError(
                                "spreadsheet_source_mismatch:unverifiable_formula"
                            )
                        total = SUM.fullmatch(str(cell.value))
                        if total:
                            col = column_index_from_string(total[1]) - 1
                            if all(col < len(source) for source in source_rows):
                                try:
                                    expected_total = sum(
                                        Decimal(source[col]) for source in source_rows
                                    )
                                except InvalidOperation:
                                    continue
                                actual_total = cached[sheet.title][
                                    cell.coordinate
                                ].value
                                if not isinstance(
                                    actual_total, (int, float)
                                ) or not math.isclose(
                                    float(expected_total),
                                    actual_total,
                                    rel_tol=1e-12,
                                    abs_tol=1e-12,
                                ):
                                    raise ValueError(
                                        "spreadsheet_source_mismatch:cached_total"
                                    )
                        continue
                    category, amount = (
                        column_index_from_string(match[1]) - 1,
                        column_index_from_string(match[3]) - 1,
                    )
                    if any(
                        max(category, amount) >= len(source) for source in source_rows
                    ):
                        raise ValueError("spreadsheet_source_mismatch:columns")
                    expected = sum(
                        Decimal(source[amount])
                        for source in source_rows
                        if source[category].casefold() == match[2].casefold()
                    )
                    actual_value = cached[sheet.title][cell.coordinate].value
                    if not isinstance(actual_value, (int, float)) or not math.isclose(
                        float(expected), actual_value, rel_tol=1e-12, abs_tol=1e-12
                    ):
                        raise ValueError("spreadsheet_source_mismatch:cached_total")
    finally:
        formulas.close()
        cached.close()
