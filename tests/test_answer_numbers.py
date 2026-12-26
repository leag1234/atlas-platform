"""Result numbers confronted with the turn's own values (fictional data only)."""

from __future__ import annotations

import asyncio
import io
import json
import os
import unittest
from decimal import Decimal
from typing import Any
from unittest.mock import patch

from services.orchestrator import answer_numbers, number_provenance
from services.orchestrator.chat_pipeline import process
from services.orchestrator.chat_schema import ChatRequest
from services.orchestrator.interactions import Interaction
from services.orchestrator.loop import Limits, Query, Turn, run
from services.orchestrator.number_provenance import Provenance


def gaps(answer: str, evidence: object = None, said: str = "") -> list[str]:
    tracker = Provenance()
    if evidence is not None:
        tracker.collect(evidence)
    return [gap.reason for gap in tracker.gaps(answer, [said] if said else [])]


def workbook(rows: list[list[object]], title: str = "Plan") -> bytes:
    """A workbook with cached formula values, as Atlas's builds store it."""
    from openpyxl import Workbook, load_workbook

    book = Workbook()
    sheet = book.worksheets[0]
    sheet.title = title
    for row in rows:
        sheet.append([cell[0] if isinstance(cell, tuple) else cell for cell in row])
    buffer = io.BytesIO()
    book.save(buffer)
    # Cache each formula's value the way the build does (formulas.py).
    import zipfile
    import xml.etree.ElementTree as ET

    namespace = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    cached = {
        f"{chr(65 + column)}{index + 1}": cell[1]
        for index, row in enumerate(rows)
        for column, cell in enumerate(row)
        if isinstance(cell, tuple)
    }
    source = zipfile.ZipFile(io.BytesIO(buffer.getvalue()))
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as target:
        for name in source.namelist():
            raw = source.read(name)
            if name == "xl/worksheets/sheet1.xml":
                root = ET.fromstring(raw)
                for cell in root.iter(namespace + "c"):
                    if cell.attrib["r"] in cached:
                        value = cell.find(namespace + "v")
                        if value is None:
                            value = ET.SubElement(cell, namespace + "v")
                        value.text = repr(cached[cell.attrib["r"]])
                raw = ET.tostring(root, encoding="utf-8", xml_declaration=True)
            target.writestr(name, raw)
    load_workbook(io.BytesIO(output.getvalue()), data_only=True).close()
    return output.getvalue()


LEDGER: list[list[object]] = [
    ["Item", "Amount"],
    ["Rent", 1450],
    ["Groceries", 380.5],
    ["Ferry pass", 64],
    ["Monthly outgoings", ("=SUM(B2:B4)", 1894.5)],
    ["Yearly outgoings", ("=B5*12", 22734)],
]


class WrittenCalculations(unittest.TestCase):
    def test_a_wrong_written_sum_names_the_right_total(self) -> None:
        found = gaps("Budget: 34 + 71 + 19 + 205 = 310 euros, under the 320 cap.")
        self.assertEqual(len(found), 1)
        self.assertIn("310", found[0])
        self.assertIn("gives 329", found[0])

    def test_european_and_english_formats(self) -> None:
        found = gaps("Somme : 1 234,50 + 2 000,25 = 3 334,75 €.")
        self.assertEqual(len(found), 1)
        self.assertIn("3234,75", found[0])
        found = gaps("Sum: 1,234.50 + 2,000.25 = 3,234.75 dollars.")
        self.assertEqual(found, [])
        found = gaps("Summe: 1234.5 + 18 = 1250.5 Kronen.")
        self.assertEqual(len(found), 1)
        self.assertIn("1252.5", found[0])

    def test_correct_sums_have_no_gap(self) -> None:
        self.assertEqual(gaps("Total: 12 + 30 + 8 = 50 lei; average 50 / 2 = 25."), [])


class ListedSums(unittest.TestCase):
    def test_a_total_after_a_list_is_its_sum(self) -> None:
        answer = (
            "Estimated costs:\n- Bus to Varnholm: 27 €\n- Two nights: 188 €\n"
            "- Museum: 14 €\n\n**Total: 219 €**, within your 230 € envelope."
        )
        found = gaps(answer)
        self.assertEqual(len(found), 1)
        self.assertIn("27 + 188 + 14", found[0])
        self.assertIn("sum to 229", found[0])
        fixed = answer.replace("219", "229")
        self.assertEqual(gaps(fixed), [])

    def test_a_table_column_total(self) -> None:
        answer = (
            "| Poste | Montant |\n|---|---|\n| Train | 52,40 |\n| Gîte | 310,00 |\n"
            "| **Total** | 352,40 |"
        )
        found = gaps(answer)
        self.assertEqual(len(found), 1)
        self.assertIn("362,40", found[0])

    def test_remainders_subtotals_and_mixed_items_are_not_sums(self) -> None:
        remainder = "- Budget: 500\n- Spent: 380\n- Remaining: 120"
        self.assertEqual(gaps(remainder), [])
        nested = (
            "- Transport: 90\n  - Coach: 40\n  - Taxi: 50\n- Lodging: 200\nTotal: 290"
        )
        self.assertEqual(gaps(nested), [])
        subtotal = (
            "- Coach: 40\n- Taxi: 50\n- Transport: 90\n- Lodging: 200\nTotal: 290"
        )
        self.assertEqual(gaps(subtotal), [])
        mixed = "- 3 nights: 270\n- Breakfast: 45\nTotal: 300"
        self.assertEqual(gaps(mixed), [])

    def test_a_total_backed_by_a_tool_result_is_not_contradicted(self) -> None:
        answer = "- Coach: 40\n- Taxi: 50\n\nTotal: 95"
        self.assertEqual(gaps(answer, {"value": "95"}), [])
        self.assertEqual(len(gaps(answer)), 1)


class DeliveredWorkbook(unittest.TestCase):
    def tracker(self) -> Provenance:
        tracker = Provenance()
        found = answer_numbers.values_of(workbook(LEDGER), ".xlsx", "ledger.xlsx")
        assert found is not None
        tracker.add_file(found)
        return tracker

    def test_a_quoted_value_absent_from_the_file_cites_the_file(self) -> None:
        tracker = self.tracker()
        found = tracker.gaps(
            "Your workbook is ready: yearly outgoings come to 21 500.", []
        )
        self.assertEqual(len(found), 1)
        self.assertIn("ledger.xlsx", found[0].reason)
        self.assertIn("22734", found[0].reason)
        self.assertIn("Plan!B6", found[0].reason)

    def test_quoting_the_file_values_is_consistent(self) -> None:
        tracker = self.tracker()
        answer = (
            "Les sorties mensuelles (monthly outgoings) font 1 894,50 et les "
            "yearly outgoings 22 734. Rent stays at 1450; over 12 months."
        )
        self.assertEqual(tracker.gaps(answer, []), [])

    def test_a_count_near_a_label_is_another_quantity(self) -> None:
        tracker = self.tracker()
        self.assertEqual(
            tracker.gaps("Yearly outgoings are spread over 3 accounts.", []), []
        )

    def test_values_count_as_evidence(self) -> None:
        tracker = self.tracker()
        report = tracker.report("The total is 1894.5.", [])
        self.assertEqual(report.evidence, 1)


class StoredFiles(unittest.TestCase):
    def test_files_of_the_turn_are_read_once_from_the_store(self) -> None:
        import hashlib

        raw = workbook(LEDGER)
        reads: list[tuple[str, str]] = []

        class Broker:
            async def public(
                self, method: str, tail: str
            ) -> tuple[int, dict[str, Any]]:
                item = {
                    "id": "f-9",
                    "version_id": "v-3",
                    "sha256": hashlib.sha256(raw).hexdigest(),
                }
                return 200, {"items": [item]}

            async def content(self, file_id: str, version: str, limit: int) -> bytes:
                reads.append((file_id, version))
                return raw

        class Execution:
            broker = Broker()

        class Tools:
            execution = Execution()
            deliverables = [
                {"relative_path": "out/ledger.xlsx", "file_version_id": "v-3"}
            ]

        tracker = Provenance()
        asyncio.run(answer_numbers.load(Tools(), tracker))
        asyncio.run(answer_numbers.load(Tools(), tracker))
        self.assertEqual(reads, [("f-9", "v-3")])
        self.assertEqual([item.name for item in tracker.files], ["ledger.xlsx"])
        self.assertIn(Decimal("22734"), tracker.values)


class Scripted:
    def __init__(self, turns: list[Turn]) -> None:
        self.turns = turns
        self.seen: list[list[dict[str, object]]] = []

    def estimate(self, messages: list[dict[str, object]]) -> Any:
        from services.orchestrator.loop import Reservation

        return Reservation(10, Decimal("0.001"))

    async def complete(self, messages: list[dict[str, object]], timeout: float) -> Turn:
        self.seen.append(json.loads(json.dumps(messages)))
        return self.turns.pop(0)


class NoTools:
    deliverables: list[dict[str, Any]] = []

    def estimate(self, call: Any) -> Any:
        from services.orchestrator.loop import Reservation

        return Reservation(0, Decimal(0))


def work_limits() -> Limits:
    with patch("services.orchestrator.code_workspace.work_enabled", return_value=True):
        return Limits(
            profile="atlas-qwen",
            tokens=None,
            tool_calls=4,
            wall_clock=120,
            cost=Decimal("1"),
            model_calls=4,
            code_mode=True,
        )


class WorkSendBack(unittest.TestCase):
    def play(
        self, flag: str, first: str, second: str = "Corrected: 9 + 14 + 6 = 29."
    ) -> tuple[Any, Scripted, list[str]]:
        model = Scripted([Turn(first), Turn(second)])
        with (
            patch.dict(os.environ, {"ATLAS_NUMBER_PROVENANCE": flag}),
            self.assertLogs(number_provenance.LOGGER, "INFO") as logs,
        ):
            number_provenance.LOGGER.info("start")
            result = asyncio.run(
                answer_numbers.tracked(
                    run(
                        Query(question="Add my three crates", lang="en"),
                        model,
                        NoTools(),  # type: ignore[arg-type]
                        "",
                        work_limits(),
                        final_only=True,
                    ),
                    NoTools(),
                    ["Add my three crates"],
                )
            )
        return (
            result,
            model,
            [line for line in logs.output if "number_provenance " in line],
        )

    def test_revise_sends_the_answer_back_once_with_the_gap(self) -> None:
        result, model, lines = self.play("revise", "Crates: 9 + 14 + 6 = 31.")
        self.assertEqual(result.text, "Corrected: 9 + 14 + 6 = 29.")
        self.assertEqual(len(model.seen), 2)
        self.assertIn("gives 29", str(model.seen[-1][-1]["content"]))
        fields = json.loads(lines[0].split("number_provenance ", 1)[1])
        self.assertEqual(
            (fields["mode"], fields["revised"], fields["gaps"], fields["gaps_after"]),
            ("revise", True, 1, 0),
        )

    def test_a_worse_revision_keeps_the_first_answer(self) -> None:
        # One proven gap sent back; the revision brought two: the first stays.
        first = "Crates: 9 + 14 + 6 = 31."
        result, model, _ = self.play(
            "revise", first, "Crates: 9 + 14 + 6 = 31, and 7 + 8 = 16."
        )
        self.assertEqual(len(model.seen), 2)
        self.assertEqual(result.text, first)

    def test_log_mode_never_sends_back(self) -> None:
        result, model, lines = self.play("log", "Crates: 9 + 14 + 6 = 31.")
        self.assertEqual(result.text, "Crates: 9 + 14 + 6 = 31.")
        self.assertEqual(len(model.seen), 1)
        fields = json.loads(lines[0].split("number_provenance ", 1)[1])
        self.assertEqual((fields["revised"], fields["gaps"]), (False, 1))

    def test_a_consistent_answer_is_not_sent_back(self) -> None:
        result, model, _ = self.play("revise", "Crates: 9 + 14 + 6 = 29.")
        self.assertEqual(len(model.seen), 1)


def plain_book(sheets: dict[str, list[list[object]]]) -> bytes:
    """A workbook of typed values and uncached formulas, one sheet per entry."""
    from openpyxl import Workbook

    book = Workbook()
    book.remove(book.worksheets[0])
    for title, rows in sheets.items():
        sheet = book.create_sheet(title)
        for row in rows:
            sheet.append(row)
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def deck(texts: list[str]) -> bytes:
    from pptx import Presentation
    from pptx.util import Inches

    presentation = Presentation()
    for text in texts:
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        box = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(2))
        box.text_frame.text = text
    buffer = io.BytesIO()
    presentation.save(buffer)
    return buffer.getvalue()


def file_tracker(*files: tuple[bytes, str], request: str) -> Provenance:
    tracker = Provenance(request=request)
    for raw, name in files:
        found = answer_numbers.values_of(raw, name[name.rfind(".") :], name)
        assert found is not None
        tracker.add_file(found)
    return tracker


MONTHS_FR = [
    "Janvier",
    "Fevrier",
    "Mars",
    "Avril",
    "Mai",
    "Juin",
    "Juillet",
    "Aout",
    "Septembre",
    "Octobre",
    "Novembre",
    "Decembre",
]
BUDGET_FR = (
    "Prépare un classeur de budget 2027 pour nous 3, une feuille par mois sur "
    "12 mois : loyer 1 140 €, courses 415,80 €, électricité 96 €, "
    "assurance habitation 27 € et abonnement transport 75,40 €. Ajoute une "
    "prime unique de 480 € en mars, versée le 15/03."
)


def monthly(categories: list[tuple[str, float]], bonus: dict[str, float]) -> bytes:
    sheets = {}
    for month in MONTHS_FR:
        rows: list[list[object]] = [["Poste", "Montant"]]
        rows += [[label, -amount] for label, amount in categories]
        if month in bonus:
            rows.append(["Prime", bonus[month]])
        rows.append(["Solde", f"=SUM(B2:B{len(rows)})"])
        sheets[month] = rows
    return plain_book(sheets)


EXPENSES = [
    ("Loyer", 1140),
    ("Courses", 415.8),
    ("Electricite", 96),
    ("Assurance habitation", 27),
    ("Transport", 75.4),
]


class GivenValues(unittest.TestCase):
    def values(self, request: str) -> list[Decimal]:
        return [given.value for given in number_provenance.given_values(request)]

    def test_amounts_are_read_counts_years_and_dates_are_not(self) -> None:
        self.assertEqual(
            self.values(BUDGET_FR),
            [Decimal(v) for v in ("1140", "415.80", "96", "27", "75.40", "480")],
        )

    def test_english_formats_signs_and_percentages(self) -> None:
        request = (
            "Make a 5-slide deck for the 2026 review of our 4 stores: revenue "
            "$1,284,500.75, refunds -€3,200, a 12.5% margin, and a target of "
            "€2,000 per store. Meeting on 2026-02-14 at 10:30, 1920x1080."
        )
        self.assertEqual(
            self.values(request),
            [Decimal(v) for v in ("1284500.75", "3200", "12.5", "2000")],
        )

    def test_attached_documents_are_not_the_request(self) -> None:
        request = (
            "Turn this into a workbook.\n<attached_files>\nInvoice 4471: "
            "8 920,00 €\n</attached_files>"
        )
        self.assertEqual(self.values(request), [])

    def test_context_quotes_the_request_words(self) -> None:
        given = number_provenance.given_values(BUDGET_FR)[-1]
        self.assertEqual(given.context, "prime unique de 480 € en mars,")


class GivenDataInFiles(unittest.TestCase):
    def test_a_missing_category_is_a_gap_with_its_context(self) -> None:
        raw = monthly(
            [item for item in EXPENSES if item[0] != "Assurance habitation"],
            {"Mars": 480},
        )
        tracker = file_tracker((raw, "budget.xlsx"), request=BUDGET_FR)
        given, gaps = tracker.given_gaps(BUDGET_FR)
        self.assertEqual(given, 6)
        self.assertEqual([gap.token for gap in gaps], ["27"])
        self.assertTrue(gaps[0].given)
        self.assertIn(
            "27 (… €, assurance habitation 27 € et abonnement …)", gaps[0].reason
        )
        self.assertIn("not found in the delivered file", gaps[0].reason)

    def test_a_missing_one_off_amount_is_a_gap(self) -> None:
        raw = monthly(EXPENSES, {})
        tracker = file_tracker((raw, "budget.xlsx"), request=BUDGET_FR)
        _, gaps = tracker.given_gaps(BUDGET_FR)
        self.assertEqual([gap.token for gap in gaps], ["480"])

    def test_every_given_amount_present_signed_or_in_formulas(self) -> None:
        raw = monthly(EXPENSES, {"Mars": 480})
        tracker = file_tracker((raw, "budget.xlsx"), request=BUDGET_FR)
        self.assertEqual(tracker.given_gaps(BUDGET_FR)[1], [])
        request = (
            "Build a cash-flow sheet for 3 months: payroll 18,400 per month and a "
            "one-off equipment purchase of €6,250 in May; VAT 20 %."
        )
        raw = plain_book(
            {
                "Flow": [
                    ["Month", "Payroll", "Equipment", "VAT rate"],
                    ["April", "=-18400", 0, 0.2],
                    ["May", "=-18400", "=-6250*1", 0.2],
                    ["June", "=-18400", 0, 0.2],
                ]
            }
        )
        tracker = file_tracker((raw, "flow.xlsx"), request=request)
        self.assertEqual(tracker.given_gaps(request), (3, []))

    def test_counts_of_the_file_structure_are_satisfied(self) -> None:
        request = "Fill 120 rows with sample orders of 35,90 € each."
        rows: list[list[object]] = [["Order", "Price"]]
        rows += [[index, 35.9] for index in range(1, 121)]
        tracker = file_tracker(
            (plain_book({"Orders": rows}), "orders.xlsx"), request=request
        )
        self.assertEqual(tracker.given_gaps(request), (2, []))

    def test_amounts_in_a_deck_text_are_present(self) -> None:
        request = (
            "Six slides for the board: turnover 2,48 M€ (up from 1 975 000 €), "
            "churn 4,2 %, and the 350 000 € hiring plan."
        )
        raw = deck(
            [
                "Turnover 2 480 000 €",
                "Last year 1 975 000 €",
                "Churn 4,2 %",
                "Hiring plan 350 000 €",
                "Risks",
                "Next steps",
            ]
        )
        tracker = file_tracker((raw, "board.pptx"), request=request)
        self.assertEqual(tracker.given_gaps(request), (4, []))
        tracker = file_tracker(
            (deck(["Turnover 2 480 000 €", "Churn 4,2 %"]), "board.pptx"),
            request=request,
        )
        self.assertEqual(
            [gap.token for gap in tracker.given_gaps(request)[1]],
            ["1 975 000", "350 000"],
        )

    def test_no_delivered_file_no_gap(self) -> None:
        self.assertEqual(Provenance().given_gaps(BUDGET_FR), (6, []))

    def test_instruction_names_the_missing_values_apart(self) -> None:
        gap = number_provenance.Gap(
            0, "480", "480 (… prime unique de 480 € en …): not found", given=True
        )
        text = number_provenance.instruction([gap], work=True)
        self.assertIn("gave in the request", text)
        self.assertIn("- 480 (… prime unique de 480 € en …)", text)
        self.assertNotIn("contradict", text)


class FileTools(NoTools):
    def __init__(self, raw: bytes, name: str) -> None:
        import hashlib

        digest = hashlib.sha256(raw).hexdigest()

        class Broker:
            async def public(
                self, method: str, tail: str
            ) -> tuple[int, dict[str, Any]]:
                item = {"id": "f-1", "version_id": "v-1", "sha256": digest}
                return 200, {"items": [item]}

            async def content(self, file_id: str, version: str, limit: int) -> bytes:
                return raw

        class Execution:
            broker = Broker()

        self.execution = Execution()
        self.deliverables = [{"relative_path": name, "file_version_id": "v-1"}]


class GivenDataSendBack(unittest.TestCase):
    def play(self, flag: str, raw: bytes) -> tuple[Any, Scripted, dict[str, Any]]:
        model = Scripted(
            [Turn("Le classeur est prêt."), Turn("Le classeur est corrigé.")]
        )
        tools = FileTools(raw, "out/budget.xlsx")
        with (
            patch.dict(os.environ, {"ATLAS_NUMBER_PROVENANCE": flag}),
            self.assertLogs(number_provenance.LOGGER, "INFO") as logs,
        ):
            number_provenance.LOGGER.info("start")
            result = asyncio.run(
                answer_numbers.tracked(
                    run(
                        Query(question=BUDGET_FR, lang="fr"),
                        model,
                        tools,  # type: ignore[arg-type]
                        "",
                        work_limits(),
                        final_only=True,
                    ),
                    tools,
                    [BUDGET_FR],
                )
            )
        line = next(line for line in logs.output if "number_provenance " in line)
        return result, model, json.loads(line.split("number_provenance ", 1)[1])

    def test_revise_sends_a_missing_given_value_back_once(self) -> None:
        result, model, fields = self.play("revise", monthly(EXPENSES, {}))
        self.assertEqual(len(model.seen), 2)
        instruction = str(model.seen[-1][-1]["content"])
        self.assertIn("480 (… prime unique de 480 € en mars, …)", instruction)
        self.assertIn("publish the file again", instruction)
        self.assertEqual(result.text, "Le classeur est corrigé.")
        self.assertEqual(
            (fields["revised"], fields["given"], fields["missing"]), (True, 6, 1)
        )
        self.assertEqual(fields["missing_after"], 1)

    def test_log_mode_only_counts(self) -> None:
        result, model, fields = self.play("log", monthly(EXPENSES, {}))
        self.assertEqual(len(model.seen), 1)
        self.assertEqual(result.text, "Le classeur est prêt.")
        self.assertEqual(
            (fields["revised"], fields["given"], fields["missing"]), (False, 6, 1)
        )

    def test_a_complete_file_is_not_sent_back(self) -> None:
        _, model, fields = self.play("revise", monthly(EXPENSES, {"Mars": 480}))
        self.assertEqual(len(model.seen), 1)
        self.assertEqual((fields["missing"], fields["revised"]), (0, False))


class ChatRewrite(unittest.IsolatedAsyncioTestCase):
    async def run_turn(
        self, flag: str, answer: str, rewrite: str
    ) -> tuple[Interaction, list[dict[str, Any]], list[str]]:
        calls: list[dict[str, Any]] = []

        async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            calls.append(payload)
            return {"text": json.dumps({"answer": rewrite}), "cost_eur": "0.001"}

        async def generate(request: ChatRequest, item: Interaction) -> None:
            item.reponse = answer
            item.state = "done"

        request = ChatRequest.model_validate(
            {"messages": [{"role": "user", "content": "Plan my weekend costs"}]}
        )
        item = Interaction()
        with (
            patch.dict(os.environ, {"ATLAS_NUMBER_PROVENANCE": flag}),
            patch(
                "services.orchestrator.chat_pipeline._process_request",
                side_effect=generate,
            ),
            patch.object(answer_numbers, "_complete", side_effect=complete),
            self.assertLogs(number_provenance.LOGGER, "INFO") as logs,
        ):
            number_provenance.LOGGER.info("start")
            await process(request, item)
        return (
            item,
            calls,
            [line for line in logs.output if "number_provenance " in line],
        )

    WRONG = (
        "- Kayak hire: 45\n- Cabin: 160\n- Meals: 38\n\nTotal: 233, which fits "
        "the 240 you set aside."
    )
    RIGHT = (
        "- Kayak hire: 45\n- Cabin: 160\n- Meals: 38\n\nTotal: 243, which is 3 "
        "over the 240 you set aside."
    )

    async def test_revise_rewrites_a_held_answer_with_the_right_total(self) -> None:
        item, calls, lines = await self.run_turn("revise", self.WRONG, self.RIGHT)
        self.assertEqual(item.reponse, self.RIGHT)
        self.assertEqual(len(calls), 1)
        self.assertIn("sum to 243", calls[0]["messages"][1]["content"])
        fields = json.loads(lines[0].split("number_provenance ", 1)[1])
        self.assertEqual((fields["revised"], fields["gaps_after"]), (True, 0))

    async def test_a_rewrite_that_keeps_the_gap_is_dropped(self) -> None:
        item, calls, _ = await self.run_turn("revise", self.WRONG, self.WRONG + " ")
        self.assertEqual(item.reponse, self.WRONG)
        self.assertEqual(len(calls), 1)

    async def test_log_mode_and_correct_answers_make_no_call(self) -> None:
        item, calls, lines = await self.run_turn("log", self.WRONG, self.RIGHT)
        self.assertEqual((item.reponse, calls), (self.WRONG, []))
        self.assertEqual(len(lines), 1)
        item, calls, _ = await self.run_turn("revise", self.RIGHT, self.WRONG)
        self.assertEqual((item.reponse, calls), (self.RIGHT, []))


if __name__ == "__main__":
    unittest.main()
