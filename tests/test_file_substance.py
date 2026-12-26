"""A delivered workbook is checked on what its formulas read, and every model
that reads it sees computed values (packages/doc_render/references.py)."""

from __future__ import annotations

from collections.abc import Sequence
from io import BytesIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
import unittest
from unittest.mock import Mock, patch

from openpyxl import Workbook, load_workbook

from packages.doc_render.formulas import cache_formulas
from packages.doc_render.references import (
    BESIDE,
    EMPTY,
    LABEL,
    MISALIGNED,
    SHORT,
    STOPS,
    Finding,
    findings,
    formula_values,
    formula_view,
    workbook_text,
)
from packages.doc_render.schema import Content
from services.orchestrator import deliverable_check, work_closing
from services.orchestrator.project_document_tools import substance_check

Rows = Sequence[Sequence[Any]]


def built(sheets: dict[str, Rows]) -> bytes:
    """A workbook of these sheets, its formulas computed and cached."""
    book = Workbook()
    book.remove(book.worksheets[0])
    for title, rows in sheets.items():
        sheet = book.create_sheet(title)
        for row in rows:
            sheet.append(list(row))
    with TemporaryDirectory() as folder:
        path = Path(folder) / "book.xlsx"
        book.save(path)
        cache_formulas(path)
        return path.read_bytes()


def codes(raw: bytes) -> list[str]:
    return [finding.code for finding in findings(raw)]


# Invented ledgers: a header, then lines; labels in several languages.
LEDGERS = (
    ("Posten", "Betrag", ["Verkauf Nord", "Zuschuss", "Rücklage", "Miete"]),
    ("Rubro", "Importe", ["Ventas feria", "Donativos", "Ahorro", "Alquiler"]),
    ("Line", "Amount", ["Orchard sales", "Grants", "Savings", "Lease"]),
)


def monthly(labels: list[str], header: tuple[str, str], extra: str = "") -> Rows:
    rows: list[list[Any]] = [list(header)]
    for index, label in enumerate(labels):
        rows.append([label, 100 * (index + 1)])
        if extra and index == 0:
            # One more line, inserted after the first.
            rows.append([extra, 55])
    return rows


class ParallelReferenceTests(unittest.TestCase):
    def test_a_sheet_with_an_inserted_row_is_named_with_both_labels(self) -> None:
        for first, second, labels in LEDGERS:
            with self.subTest(labels=labels[0]):
                sheets: dict[str, Rows] = {}
                for month in range(1, 13):
                    extra = "Sonderposten" if month == 7 else ""
                    sheets[f"P{month:02}"] = monthly(labels, (first, second), extra)
                # The summary reads row 3 (the second line) of every month.
                sheets["Summary"] = [["Month", labels[1]]] + [
                    [f"P{month:02}", f"='P{month:02}'!B3"] for month in range(1, 13)
                ]
                found = findings(built(sheets))
                self.assertEqual(sorted(f.code for f in found), [MISALIGNED, LABEL])
                # The summary's column names the line read: the same cell is
                # found by its label too, with the line of that name.
                named = next(f for f in found if f.code == LABEL)
                self.assertEqual(
                    (named.cell, named.target_sheet, named.suggestion),
                    ("B8", "P07", "B4"),
                )
                finding = next(f for f in found if f.code == MISALIGNED)
                self.assertEqual(finding.target_sheet, "P07")
                self.assertEqual((finding.sheet, finding.cell), ("Summary", "B8"))
                self.assertEqual(finding.found, "Sonderposten")
                self.assertEqual(finding.expected, labels[1])
                self.assertEqual(finding.suggestion, "B4")
                self.assertTrue(
                    finding.reason.startswith(
                        f"{MISALIGNED}:B8:sheet_Summary:refers_to:B3:sheet_P07"
                    )
                )
                self.assertIn("Sonderposten", finding.view)

    def test_one_formula_adding_the_same_cell_of_each_sheet(self) -> None:
        labels = ["Kiosk", "Atelier", "Reserve"]
        sheets: dict[str, Rows] = {
            name: monthly(labels, ("Item", "Value"), "Extra" if name == "Q3" else "")
            for name in ("Q1", "Q2", "Q3", "Q4")
        }
        sheets["Year"] = [["Total atelier", "=Q1!B3+Q2!B3+Q3!B3+Q4!B3"]]
        found = findings(built(sheets))
        self.assertEqual(
            [(f.code, f.target_sheet) for f in found], [(MISALIGNED, "Q3")]
        )

    def test_sheets_of_different_lengths_read_at_their_own_rows_pass(self) -> None:
        lengths = {"North": 3, "South": 5, "East": 4, "West": 2}
        sheets: dict[str, Rows] = {}
        summary: list[list[Any]] = [["Region", "Total"]]
        for name, count in lengths.items():
            rows: list[list[Any]] = [["Lot", "Kg"]]
            rows += [[f"Lot {i}", 10 + i] for i in range(1, count + 1)]
            rows.append(["Total", f"=SUM(B2:B{count + 1})"])
            sheets[name] = rows
            summary.append([name, f"={name}!B{count + 2}"])
        sheets["Summary"] = summary
        self.assertEqual(codes(built(sheets)), [])

    def test_a_range_that_misses_a_line_on_one_sheet(self) -> None:
        sheets: dict[str, Rows] = {}
        for name in ("W1", "W2", "W3", "W4"):
            count = 5 if name == "W2" else 4
            sheets[name] = [["Task", "Hours"]] + [
                [f"Task {i}", i] for i in range(1, count + 1)
            ]
        sheets["Sum"] = [[name, f"=SUM({name}!B2:B5)"] for name in sheets]
        found = findings(built(sheets))
        self.assertEqual([(f.code, f.target_sheet) for f in found], [(SHORT, "W2")])
        self.assertEqual(found[0].suggestion, "B2:B6")


def off_by_one(
    column: int, incomes: list[str], costs: list[str], section: tuple[str, str]
) -> Rows:
    """Every formula one row off: a total over the section label and all
    lines but the last, a balance reading the last lines beside the totals."""
    pad = [""] * (column - 2)
    rows: list[list[Any]] = [["Item", *pad, "Amount"], [section[0], *pad, None]]
    rows += [[label, *pad, 100 + 10 * i] for i, label in enumerate(incomes)]
    letter = "ABCDEFGH"[column - 1]
    income_end = 2 + len(incomes)
    rows.append(["Total", *pad, f"=SUM({letter}2:{letter}{income_end - 1})"])
    rows.append([section[1], *pad, None])
    start = len(rows) + 1
    rows += [[label, *pad, 20 + i] for i, label in enumerate(costs)]
    cost_end = len(rows)
    rows.append(["Total", *pad, f"=SUM({letter}{start - 1}:{letter}{cost_end - 1})"])
    rows.append(["Balance", *pad, f"={letter}{income_end}-{letter}{cost_end}"])
    return rows


def correct(
    column: int, incomes: list[str], costs: list[str], section: tuple[str, str]
) -> Rows:
    """The same ledger with sub-totals per section and a grand total."""
    pad = [""] * (column - 2)
    letter = "ABCDEFGH"[column - 1]
    rows: list[list[Any]] = [["Item", *pad, "Amount"], [section[0], *pad, None]]
    rows += [[label, *pad, 100 + 10 * i] for i, label in enumerate(incomes)]
    income_total = len(rows) + 1
    rows.append(["Total", *pad, f"=SUM({letter}3:{letter}{income_total - 1})"])
    rows.append([section[1], *pad, None])
    start = len(rows) + 1
    half = max(1, len(costs) // 2)
    rows += [[label, *pad, 20 + i] for i, label in enumerate(costs[:half])]
    first_sub = len(rows) + 1
    rows.append(["Sub", *pad, f"=SUM({letter}{start}:{letter}{first_sub - 1})"])
    rows += [[label, *pad, 30 + i] for i, label in enumerate(costs[half:])]
    second_sub = len(rows) + 1
    rows.append(
        ["Sub", *pad, f"=SUM({letter}{first_sub + 1}:{letter}{second_sub - 1})"]
    )
    rows.append(["Total", *pad, f"={letter}{first_sub}+{letter}{second_sub}"])
    rows.append(["Balance", *pad, f"={letter}{income_total}-{letter}{second_sub + 1}"])
    return rows


SHAPES = (
    (
        2,
        ["Salaire Ana", "Salaire Rui"],
        ["Loyer", "Courses", "Bus"],
        ("Revenus", "Charges"),
    ),
    (
        3,
        ["Honorar", "Tantiemen", "Zinsen"],
        ["Strom", "Wasser", "Funk", "Kita"],
        ("Einnahmen", "Ausgaben"),
    ),
    (
        4,
        ["Grant", "Fees"],
        ["Venue", "Catering", "Print", "Travel", "Prizes"],
        ("In", "Out"),
    ),
)


class OffByOneTests(unittest.TestCase):
    def test_totals_one_row_off_are_found_with_the_cells_left_out(self) -> None:
        for column, incomes, costs, section in SHAPES:
            with self.subTest(column=column, lines=len(incomes) + len(costs)):
                raw = built({"1": off_by_one(column, incomes, costs, section)})
                found = findings(raw)
                stops = [f for f in found if f.code == STOPS]
                self.assertEqual(len(stops), 2)
                letter = "ABCDEFGH"[column - 1]
                self.assertEqual(stops[0].found, f"{letter}{2 + len(incomes)}")
                self.assertIn(f"{section[0]} (empty)", stops[0].view)
                beside = [f for f in found if f.code == BESIDE]
                self.assertEqual(len(beside), 2)
                self.assertEqual(beside[0].suggestion, f"{letter}{3 + len(incomes)}")

    def test_a_summary_reading_the_same_wrong_cells_is_shown_with_labels(self) -> None:
        column, incomes, costs, section = SHAPES[0]
        months = {
            str(m): off_by_one(column, incomes, costs, section) for m in (1, 2, 3)
        }
        months["Summary"] = [["Month", "Income"]] + [
            [m, f"='{m}'!B4"] for m in ("1", "2", "3")
        ]
        raw = built(months)
        view = formula_view(raw)
        self.assertIn("Summary!B2", view)
        self.assertIn("reads '1'!B4 [Salaire Rui] 110", view)
        # Repeated sheets are shown once, then by their values.
        self.assertIn("2: 3 formulas as on sheet 1", view)
        self.assertNotIn("2!B5 ", view)

    def test_correct_ledgers_with_sub_totals_pass(self) -> None:
        for column, incomes, costs, section in SHAPES:
            with self.subTest(column=column):
                raw = built({"1": correct(column, incomes, costs, section)})
                self.assertEqual(codes(raw), [])

    def test_a_column_total_and_shares_of_it_pass(self) -> None:
        rows: list[list[Any]] = [["Crop", "Tonnes", "Share"]]
        for row, (crop, tonnes) in enumerate(
            (("Rye", 12), ("Oats", 30), ("Flax", 8)), 2
        ):
            rows.append([crop, tonnes, f"=B{row}/B$5"])
        rows.append(["Total", "=SUM(B2:B4)", "=SUM(C2:C4)"])
        rows.append(["Average", "=AVERAGE(B2:B4)", None])
        rows.append(["Spread", "=B3-B4", None])
        self.assertEqual(codes(built({"Harvest": rows})), [])


class EmptyInputTests(unittest.TestCase):
    def test_totals_over_empty_lines_are_reported(self) -> None:
        rows: list[list[Any]] = [["Article", "Qty", "Price", "Amount"]]
        for row in range(2, 7):
            rows.append([None, None, None, f'=IF(B{row}="","",B{row}*C{row})'])
        rows.append(["Total", "=SUM(B2:B6)", None, "=SUM(D2:D6)"])
        raw = built({"Order": rows, "Recap": [["Total", "=Order!D7"]]})
        found = findings(raw)
        self.assertEqual({f.code for f in found}, {EMPTY})
        self.assertEqual(
            sorted((f.sheet, f.cell) for f in found),
            [("Order", "B7"), ("Order", "D7"), ("Recap", "B1")],
        )
        self.assertIn(":reads:B2_B6:sheet_Order", found[0].reason)

    def test_a_filled_workbook_has_no_empty_finding(self) -> None:
        rows: list[list[Any]] = [["Article", "Qty", "Price", "Amount"]]
        for row, (name, qty, price) in enumerate(
            (("Lantern", 2, 9.5), ("Rope", 1, 4), (None, None, None)), 2
        ):
            rows.append([name, qty, price, f'=IF(B{row}="","",B{row}*C{row})'])
        rows.append(["Total", "=SUM(B2:B4)", None, "=SUM(D2:D4)"])
        self.assertEqual(codes(built({"Order": rows})), [])


class ReaderTests(unittest.TestCase):
    def raw(self) -> bytes:
        return built(
            {
                "Ventes": [
                    ["Produit", "Ventes"],
                    ["Miel", 1250],
                    ["Cire", 310.5],
                    ["Total", "=SUM(B2:B3)"],
                ]
            }
        )

    def test_formula_cells_are_read_as_their_computed_values(self) -> None:
        raw = self.raw()
        self.assertEqual(formula_values(raw), {("Ventes", "B4"): "1560.5"})
        text = workbook_text(raw)
        self.assertIn("Total | 1560.5", text)
        self.assertNotIn("=SUM", text)
        self.assertIn(
            "Ventes!B4 [Total] = 1560.5 (=SUM(B2:B3)) reads B2:B3: Miel, Cire",
            formula_view(raw),
        )

    def test_the_check_and_the_closing_read_values(self) -> None:
        content = Content.model_validate(
            dict(
                title="Ventes",
                sections=[
                    dict(
                        heading="Ventes",
                        tables=[
                            dict(
                                headers=["Produit", "Ventes"],
                                rows=[
                                    ["Miel", "1250"],
                                    ["Cire", "310.5"],
                                    ["Total", "=SUM(B2:B3)"],
                                ],
                            )
                        ],
                    )
                ],
            )
        )
        raw = self.raw()
        with patch.dict(os.environ, {"ATLAS_FILE_SUBSTANCE": "on"}):
            text = deliverable_check.shown_text(content, ".xlsx", raw, "")
        self.assertIn("Total | 1560.5", text)
        self.assertTrue(text.startswith("Formulas "))
        with patch.dict(os.environ, {"ATLAS_FILE_SUBSTANCE": "off"}):
            before = deliverable_check.shown_text(content, ".xlsx", raw, "")
        self.assertEqual(before, deliverable_check.drawn_text(content))
        self.assertIn("Total | =SUM(B2:B3)", before)
        # A file built without content (the office engine) is read the same way.
        with patch.dict(os.environ, {"ATLAS_FILE_SUBSTANCE": "on"}):
            engine = deliverable_check.shown_text(None, ".xlsx", raw, "preview")
        self.assertIn("Total | 1560.5", engine)
        with patch.dict(os.environ, {"ATLAS_FILE_SUBSTANCE": "off"}):
            self.assertEqual(
                deliverable_check.shown_text(None, ".xlsx", raw, "preview"), "preview"
            )

    def test_the_closing_quotes_the_values_of_a_workbook(self) -> None:
        receipt = dict(relative_path="ventes.xlsx")
        with patch.dict(os.environ, {"ATLAS_FILE_SUBSTANCE": "on"}):
            text = work_closing.closing_instruction([receipt], outputs=[])
        self.assertIn(work_closing.FORMULA_INSTRUCTION, text)
        with patch.dict(os.environ, {"ATLAS_FILE_SUBSTANCE": "off"}):
            text = work_closing.closing_instruction([receipt], outputs=[])
        self.assertNotIn(work_closing.FORMULA_INSTRUCTION, text)


def months(
    lines: list[str],
    extra: str,
    header: tuple[str, str, str],
    names: tuple[str, str, str],
) -> dict[str, Rows]:
    """Twelve monthly sheets of the renderer's layout (category, item, amount;
    totals in the amount column), the first with one more income line, and a
    summary reading each month's totals at that month's own rows."""
    sheets: dict[str, Rows] = {}
    summary: list[list[Any]] = [["Month", *names]]
    for month in range(1, 13):
        incomes = [lines[0], extra, lines[1]] if month == 1 else lines[:2]
        rows: list[list[Any]] = [list(header)]
        rows += [["In", label, 1000 + 7 * month + i] for i, label in enumerate(incomes)]
        income = len(rows) + 1
        rows.append(["In", names[0], f"=SUM(C2:C{income - 1})"])
        rows += [["Out", label, 50 + month + i] for i, label in enumerate(lines[2:])]
        cost = len(rows) + 1
        rows.append(["Out", names[1], f"=SUM(C{income + 1}:C{cost - 1})"])
        rows.append([None, names[2], f"=C{income}-C{cost}"])
        sheets[str(month)] = rows
        summary.append(
            [
                f"M{month}",
                f"={month}!C{income}",
                f"={month}!C{cost}",
                f"={month}!C{cost + 1}",
            ]
        )
    sheets["13"] = summary
    return sheets


MONTH_CASES = (
    (
        ["Paie Léa", "Paie Tom", "Loyer", "Cantine", "Essence"],
        "Prime",
        ("Cat", "Poste", "Montant"),
        ("Total recettes", "Total dépenses", "Solde"),
    ),
    (
        ["Lohn", "Rente", "Miete", "Strom", "Bahn", "Kino"],
        "Bonus",
        ("Art", "Posten", "Betrag"),
        ("Summe Ein", "Summe Aus", "Saldo"),
    ),
)


def shifted(
    lines: list[str], names: tuple[str, str, str], extra_month: int
) -> dict[str, Rows]:
    """The renderer's layout one column off: values in B, totals in C summing
    the section label and leaving out the last line, the balance and the
    summary reading the lines beside the totals."""
    sheets: dict[str, Rows] = {}
    summary: list[list[Any]] = [["Month", *names]]
    for month in range(1, 6):
        incomes = lines[:2] + (["Extra"] if month == extra_month else [])
        rows: list[list[Any]] = [["", "A", "B"], [names[0] + " +", None, None]]
        rows += [[label, 900 + month * 3 + i, None] for i, label in enumerate(incomes)]
        income = len(rows) + 1
        rows.append([names[0], None, f"=SUM(B2:B{income - 2})"])
        rows.append([names[1] + " -", None, None])
        start = len(rows) + 1
        rows += [[label, 40 + month + i, None] for i, label in enumerate(lines[2:])]
        cost = len(rows) + 1
        rows.append([names[1], None, f"=SUM(B{start - 1}:B{cost - 2})"])
        rows.append([names[2], None, f"=B{income - 1}-B{cost - 1}"])
        sheets[str(month)] = rows
        summary.append(
            [
                f"M{month}",
                f"={month}!B{income - 1}",
                f"={month}!B{cost - 1}",
                f"={month}!C{cost + 1}",
            ]
        )
    sheets["Summary"] = summary
    return sheets


class SummaryShapeTests(unittest.TestCase):
    def test_months_of_different_lengths_read_at_their_own_rows_pass(self) -> None:
        for lines, extra, header, names in MONTH_CASES:
            with self.subTest(names=names[0]):
                self.assertEqual(codes(built(months(lines, extra, header, names))), [])

    def test_totals_in_the_next_column_one_row_off_are_found(self) -> None:
        for lines, extra, header, names in MONTH_CASES:
            with self.subTest(names=names[0]):
                found = findings(built(shifted(lines, names, extra_month=4)))
                kinds = {f.code for f in found}
                self.assertLessEqual({STOPS, BESIDE, LABEL}, kinds)
                stop = next(f for f in found if f.code == STOPS and f.sheet == "1")
                self.assertEqual((stop.cell, stop.found), ("C5", "B4"))
                # The summary's column names a line of the month it reads.
                named = next(f for f in found if f.code == LABEL and f.cell == "B2")
                self.assertEqual(named.target, "B4")
                self.assertEqual(named.expected, names[0])
                self.assertEqual(named.suggestion, "C5")

    def test_a_refusal_names_each_kind_first(self) -> None:
        lines, _, _, names = MONTH_CASES[0]
        tools = Mock()
        tools.turn_deadline = None
        with self.assertRaises(ValueError) as caught:
            substance_check(tools, built(shifted(lines, names, extra_month=2)), 1.0)
        first = [
            line.split(":", 1)[0] for line in str(caught.exception).splitlines()[:3]
        ]
        self.assertEqual(sorted(first), sorted([STOPS, BESIDE, LABEL]))
        self.assertIn("more of the same kinds", str(caught.exception))


class PublicationTests(unittest.TestCase):
    def raw(self) -> bytes:
        return built({"1": off_by_one(*SHAPES[1])})

    def test_same_bytes_refused_once_then_published_without_a_note(self) -> None:
        # Built once: a file built again a second later has other bytes.
        raw = self.raw()
        tools = Mock()
        tools.turn_deadline = None
        with self.assertRaises(ValueError) as caught:
            substance_check(tools, raw, 1.0)
        message = str(caught.exception)
        self.assertTrue(
            message.startswith(f"{STOPS}:C6:sheet_1:range:C2_C4:leaves_out:C5: ")
        )
        self.assertIn("Now: '1'!C6 [Total] = 210 (=SUM(C2:C4))", message)
        self.assertIn("Einnahmen (empty)", message)
        self.assertIn(f"{BESIDE}:", message)
        self.assertIn("Never invent values", message)
        self.assertEqual(tools.substance_refusals[STOPS], 1)
        self.assertEqual(tools.substance_refusals[BESIDE], 1)
        # The same bytes again are kept: logged, never handed to the person.
        with self.assertLogs(
            "services.orchestrator.project_document_tools", "WARNING"
        ) as logged:
            note = substance_check(tools, raw, 1.0)
        self.assertEqual(note, "")
        self.assertIn("publish_kept_after_refusal", logged.output[0])
        self.assertIn('"refused_before": true', logged.output[0])

    def test_a_new_wrong_file_is_refused_again_up_to_the_bound(self) -> None:
        # Refused once per kind, the model republished another wrong file and it
        # was kept (staging 379): each new wrong file is refused while time fits.
        from services.orchestrator.project_document_tools import SUBSTANCE_REFUSALS

        lines, _, _, names = MONTH_CASES[0]
        tools = Mock()
        tools.turn_deadline = None
        for month in range(SUBSTANCE_REFUSALS):
            with self.assertRaises(ValueError):
                substance_check(
                    tools, built(shifted(lines, names, extra_month=month + 1)), 1.0
                )
        with self.assertLogs(
            "services.orchestrator.project_document_tools", "WARNING"
        ) as logged:
            note = substance_check(
                tools, built(shifted(lines, names, extra_month=9)), 1.0
            )
        self.assertEqual(note, "")
        self.assertIn("publish_kept_after_refusal", logged.output[0])

    def test_no_refusal_without_time_for_the_repair(self) -> None:
        tools = Mock()
        tools.turn_deadline = 0.0
        tools.writing_seconds = 30.0
        with self.assertLogs(
            "services.orchestrator.project_document_tools", "WARNING"
        ) as logged:
            note = substance_check(tools, self.raw(), 1.0)
        self.assertEqual(note, "")
        self.assertIn('"refused_before": false', logged.output[0])

    def test_a_correct_workbook_passes_silently(self) -> None:
        tools = Mock()
        self.assertEqual(
            substance_check(tools, built({"1": correct(*SHAPES[2])}), 1.0), ""
        )

    def test_finding_reasons_are_machine_readable(self) -> None:
        finding = Finding(MISALIGNED, "S", "B2", "M", "C9")
        self.assertEqual(
            finding.reason, f"{MISALIGNED}:B2:sheet_S:refers_to:C9:sheet_M"
        )
        # A built file stays loadable after the read (nothing is written).
        raw = self.raw()
        findings(raw)
        load_workbook(BytesIO(raw)).close()


if __name__ == "__main__":
    unittest.main()
