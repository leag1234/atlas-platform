"""A summary refers to the results it summarises: typed copies of results of
other sheets, and totals over empty cells while other sheets hold the data,
are found (packages/doc_render/references.py)."""

from __future__ import annotations

import os
from typing import Any
import unittest
from unittest.mock import Mock, patch

from test_file_substance import Rows, built, codes

from packages.doc_render.references import COPIED, EMPTY, findings, formula_view
from services.orchestrator.project_document_tools import substance_check

# Invented ledgers in several languages: header, incomes, costs, total
# labels, the month sheet prefix and the summary header.
LEDGERS = (
    (
        ("Poste", "Montant"),
        ["Salaire", "Prime"],
        ["Loyer", "Courses", "Transport"],
        ("Total revenus", "Total dépenses", "Solde"),
        "Mois",
        ("Mois", "Revenus", "Dépenses", "Solde"),
    ),
    (
        ("Posten", "Betrag"),
        ["Gehalt", "Nebenjob"],
        ["Miete", "Lebensmittel", "Fahrkarte"],
        ("Summe Einnahmen", "Summe Ausgaben", "Saldo"),
        "Monat",
        ("Monat", "Einnahmen", "Ausgaben", "Saldo"),
    ),
    (
        ("Line", "Amount"),
        ["Wages", "Tutoring"],
        ["Rent", "Groceries", "Bus pass"],
        ("Total income", "Total costs", "Balance"),
        "Month",
        ("Month", "Income", "Costs", "Balance"),
    ),
)


def amounts(month: int) -> tuple[list[float], list[float]]:
    """Incomes and costs of a month, different every month."""
    return [2400 + 13 * month, 150 + 7 * month], [780 + month, 210 + 3 * month, 64.5]


def month_sheet(
    ledger: tuple[Any, ...], month: int, formulas: bool = True, filled: bool = True
) -> Rows:
    """Rows 2-3 incomes, 4 their total, 5-7 costs, 8 their total, 9 the
    balance; without formulas, the total rows are left empty."""
    header, incomes, costs, totals = ledger[:4]
    income, cost = amounts(month)
    rows: list[list[Any]] = [list(header)]
    rows += [
        [label, value if filled else None] for label, value in zip(incomes, income)
    ]
    rows.append([totals[0], "=SUM(B2:B3)" if formulas else None])
    rows += [[label, value if filled else None] for label, value in zip(costs, cost)]
    rows.append([totals[1], "=SUM(B5:B7)" if formulas else None])
    rows.append([totals[2], "=B4-B8" if formulas else None])
    return rows


def name(ledger: tuple[Any, ...], month: int) -> str:
    return f"{ledger[4]} {month:02}"


def year(ledger: tuple[Any, ...], summary: Rows, **month: bool) -> dict[str, Rows]:
    sheets: dict[str, Rows] = {
        name(ledger, m): month_sheet(ledger, m, **month) for m in range(1, 13)
    }
    sheets[ledger[5][0] + "s"] = summary
    return sheets


def typed_summary(ledger: tuple[Any, ...]) -> list[list[Any]]:
    """Each month's totals typed as the numbers the month computes."""
    rows: list[list[Any]] = [list(ledger[5])]
    for month in range(1, 13):
        income, cost = amounts(month)
        rows.append(
            [name(ledger, month), sum(income), sum(cost), sum(income) - sum(cost)]
        )
    rows.append(["Total", "=SUM(B2:B13)", "=SUM(C2:C13)", "=SUM(D2:D13)"])
    return rows


def linked_summary(ledger: tuple[Any, ...]) -> list[list[Any]]:
    rows: list[list[Any]] = [list(ledger[5])]
    for month in range(1, 13):
        sheet = f"'{name(ledger, month)}'"
        rows.append(
            [name(ledger, month), f"={sheet}!B4", f"={sheet}!B8", f"={sheet}!B9"]
        )
    rows.append(["Total", "=SUM(B2:B13)", "=SUM(C2:C13)", "=SUM(D2:D13)"])
    return rows


class CopiedValueTests(unittest.TestCase):
    def test_a_summary_typing_each_months_results_is_found(self) -> None:
        for ledger in LEDGERS:
            with self.subTest(ledger=ledger[4]):
                found = findings(built(year(ledger, typed_summary(ledger))))
                self.assertEqual({f.code for f in found}, {COPIED})
                self.assertEqual(len(found), 36)
                first = {f.cell: f for f in found if f.cell[1:] == "2"}
                sheet = f"'{name(ledger, 1)}'"
                self.assertEqual(first["B2"].suggestion, f"={sheet}!B4")
                self.assertEqual(first["C2"].suggestion, f"={sheet}!B8")
                self.assertEqual(first["D2"].suggestion, f"={sheet}!B9")
                last = next(f for f in found if f.cell == "C13")
                self.assertEqual(last.suggestion, f"='{name(ledger, 12)}'!B8")
                self.assertEqual(
                    last.reason,
                    f"{COPIED}:C13:sheet_{ledger[5][0]}s:copies:B8"
                    f":sheet_{name(ledger, 12)}:result",
                )
                self.assertIn("(typed) equals", last.view)
                self.assertIn(ledger[3][1], last.view)

    def test_totals_summed_by_hand_from_typed_lines_are_found(self) -> None:
        for ledger in LEDGERS:
            with self.subTest(ledger=ledger[4]):
                summary: list[list[Any]] = [list(ledger[5][:3])]
                for month in range(1, 13):
                    income, cost = amounts(month)
                    summary.append([name(ledger, month), sum(income), sum(cost)])
                found = findings(built(year(ledger, summary, formulas=False)))
                self.assertEqual({f.code for f in found}, {COPIED})
                self.assertEqual(len(found), 24)
                cell = next(f for f in found if f.cell == "C5")
                self.assertEqual(cell.expected, "sum")
                self.assertEqual(cell.suggestion, f"=SUM('{name(ledger, 4)}'!B5:B7)")

    def test_yearly_totals_typed_as_the_sum_of_monthly_lines(self) -> None:
        for ledger in LEDGERS:
            with self.subTest(ledger=ledger[4]):
                lines = ledger[1] + ledger[2]
                rows = [2, 3, 5, 6, 7]
                year_rows: list[list[Any]] = [[ledger[0][0], ledger[5][0]]]
                for label, row in zip(lines, rows):
                    total = 0.0
                    for month in range(1, 13):
                        income, cost = amounts(month)
                        total += (income + cost)[rows.index(row)]
                    year_rows.append([label, total])
                sheets = year(ledger, linked_summary(ledger))
                sheets["Y"] = year_rows
                found = findings(built(sheets))
                self.assertEqual({f.code for f in found}, {COPIED})
                self.assertEqual(len(found), 5)
                first = found[0]
                self.assertEqual((first.sheet, first.cell), ("Y", "B2"))
                self.assertEqual((first.expected, first.sheets), ("sheets", 12))
                months = ",".join(f"'{name(ledger, m)}'!B2" for m in range(1, 13))
                self.assertEqual(first.suggestion, f"=SUM({months})")

    def test_a_total_copying_the_only_income_line_is_still_a_result(self) -> None:
        # The total of one income line copies it (=B2); the summary types it.
        sheets: dict[str, Rows] = {}
        summary: list[list[Any]] = [["Kuukausi", "Tulot", "Menot"]]
        for month in range(1, 7):
            sheets[f"K{month}"] = [
                ["Rivi", "Summa"],
                ["Palkka", 3100],
                ["Tulot yht.", "=B2"],
                ["Vuokra", 840 + month],
                ["Ruoka", 390],
                ["Menot yht.", "=SUM(B4:B5)"],
            ]
            summary.append([f"K{month}", 3100, 1230 + month])
        sheets["Yhteenveto"] = summary
        found = findings(built(sheets))
        self.assertEqual({f.code for f in found}, {COPIED})
        self.assertEqual(len(found), 12)
        self.assertEqual(
            [f.suggestion for f in found if f.cell in ("B2", "B3")],
            ["='K1'!B3", "='K2'!B3"],  # K1 reads as a cell: quoted
        )

    def test_a_linked_summary_passes(self) -> None:
        for ledger in LEDGERS:
            with self.subTest(ledger=ledger[4]):
                self.assertEqual(codes(built(year(ledger, linked_summary(ledger)))), [])

    def test_the_same_salary_typed_every_month_is_an_input(self) -> None:
        # One income line, the same every month: its total equals it.
        sheets: dict[str, Rows] = {}
        for month in range(1, 13):
            sheets[f"P{month}"] = [
                ["Rubro", "Importe"],
                ["Sueldo", 2500],
                ["Clases", None],
                ["Ingresos", "=SUM(B2:B3)"],
                ["Alquiler", 900],
                ["Luz", 45 + month],
                ["Gastos", "=SUM(B5:B6)"],
                ["Saldo", "=B4-B7"],
            ]
        sheets["Resumen"] = [["Mes", "Sueldo", "Saldo"]] + [
            [f"P{m}", 2500, f"=P{m}!B8"] for m in range(1, 13)
        ]
        self.assertEqual(codes(built(sheets)), [])

    def test_one_coincidental_equal_value_is_not_reported(self) -> None:
        ledger = LEDGERS[2]
        summary = linked_summary(ledger)
        income, _ = amounts(3)
        # A target typed beside the table that happens to equal one result.
        summary.append([])
        summary.append(["Target", sum(income)])
        self.assertEqual(codes(built(year(ledger, summary))), [])

    def test_typed_parameters_read_by_formulas_pass(self) -> None:
        sheets: dict[str, Rows] = {
            "Settings": [
                ["Parameter", "Value"],
                ["Hourly rate", 45],
                ["Hours", 160],
                ["Fixed fee", 250],
            ],
            "Invoice": [
                ["Line", "Amount"],
                ["Hours", "=Settings!B3"],
                ["Rate", "=Settings!B2"],
                ["Work", "=Settings!B2*Settings!B3"],
                ["Fee", "=Settings!B4"],
                ["Total", "=B4+B5"],
            ],
        }
        self.assertEqual(codes(built(sheets)), [])

    def test_the_refusal_names_the_reference_to_write(self) -> None:
        ledger = LEDGERS[0]
        tools = Mock()
        tools.turn_deadline = None
        with self.assertRaises(ValueError) as caught:
            substance_check(tools, built(year(ledger, typed_summary(ledger))), 1.0)
        message = str(caught.exception)
        self.assertTrue(message.startswith(f"{COPIED}:B2:sheet_Moiss:copies:B4"))
        self.assertIn(
            "2570 is typed here and equals the result of the formula", message
        )
        self.assertIn("Write ='Mois 01'!B4 instead", message)
        self.assertIn("never copies their values", message)

    def test_the_view_lists_the_typed_copies_first(self) -> None:
        ledger = LEDGERS[1]
        view = formula_view(built(year(ledger, typed_summary(ledger))))
        self.assertTrue(view.startswith("Typed values equal to a result"))
        self.assertIn("Monats!B2 [Monat 01] = 2570 (typed) equals", view)
        self.assertIn("Formulas (value, formula", view)

    def test_the_switch_turns_the_new_rules_off(self) -> None:
        ledger = LEDGERS[2]
        raw = built(year(ledger, typed_summary(ledger)))
        with patch.dict(os.environ, {"ATLAS_FILE_DEPENDENCIES": "off"}):
            self.assertEqual(codes(raw), [])
            self.assertFalse(formula_view(raw).startswith("Typed"))


def empty_summary(ledger: tuple[Any, ...]) -> list[list[Any]]:
    """Month lines left empty and totals summing them."""
    rows: list[list[Any]] = [list(ledger[5][:3])]
    rows += [[name(ledger, month), None, None] for month in range(1, 13)]
    rows.append(["Total", "=SUM(B2:B13)", "=SUM(C2:C13)", "=B14-C14"])
    return rows


class SummaryOverNothingTests(unittest.TestCase):
    def test_totals_over_empty_cells_while_months_hold_data(self) -> None:
        for ledger in LEDGERS:
            with self.subTest(ledger=ledger[4]):
                found = findings(built(year(ledger, empty_summary(ledger))))
                self.assertEqual({f.code for f in found}, {EMPTY})
                self.assertEqual(sorted(f.cell for f in found), ["B14", "C14"])
                total = next(f for f in found if f.cell == "B14")
                self.assertEqual(total.sheets, 12)
                self.assertIn(f"'{name(ledger, 1)}'", total.found)
                self.assertTrue(
                    total.reason.endswith(
                        f":reads:B2_B13:sheet_{ledger[5][0]}s:data_on_sheets:12"
                    )
                )

    def test_the_refusal_says_where_the_numbers_are(self) -> None:
        tools = Mock()
        tools.turn_deadline = None
        with self.assertRaises(ValueError) as caught:
            substance_check(
                tools, built(year(LEDGERS[2], empty_summary(LEDGERS[2]))), 1.0
            )
        message = str(caught.exception)
        self.assertIn("every cell it reads is empty", message)
        self.assertIn("the numbers are on sheets 'Month 01'", message)

    def test_a_tracker_with_months_to_come_passes(self) -> None:
        for ledger in LEDGERS:
            with self.subTest(ledger=ledger[4]):
                sheets = {
                    name(ledger, m): month_sheet(ledger, m, filled=m <= 4)
                    for m in range(1, 13)
                }
                self.assertEqual(codes(built(sheets)), [])
                sheets[ledger[5][0] + "s"] = linked_summary(ledger)
                self.assertEqual(codes(built(sheets)), [])

    def test_a_table_to_fill_beside_filled_settings_passes(self) -> None:
        rows: list[list[Any]] = [["Item", "Qty", "Price", "Amount"]]
        for row in range(2, 7):
            rows.append([None, None, None, f'=IF(B{row}="","",B{row}*C{row}*Rates!B2)'])
        rows.append(["Total", None, None, "=SUM(D2:D6)"])
        sheets: dict[str, Rows] = {
            "Rates": [["Rate", "Value"], ["Markup", 1.2], ["Fee", 15]],
            "Order": rows,
        }
        self.assertEqual(codes(built(sheets)), [])


if __name__ == "__main__":
    unittest.main()
