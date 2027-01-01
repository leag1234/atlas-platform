import unittest
from unittest.mock import patch

from services.orchestrator import file_delivery


class TextDeliverableTests(unittest.TestCase):
    def test_last_fenced_block_is_the_file(self) -> None:
        answer = (
            "Here is the fictional orchard list.\n\n"
            "```csv\ntree,rows\napple,4\npear,2\n```\n\nEnjoy the harvest."
        )
        files = file_delivery.deliver_answer_files(answer, ("csv",), 5)
        self.assertEqual(files["csv"].decode(), "tree,rows\napple,4\npear,2")

    def test_markdown_written_directly_is_the_file(self) -> None:
        answer = (
            "# Liste fictive pour la cabane\n\n"
            "- [ ] Lampe frontale\n- [ ] Carte du sentier\n- [ ] Gourde"
        )
        files = file_delivery.deliver_answer_files(answer, ("md",), 5)
        text = files["md"].decode()
        self.assertIn("Lampe frontale", text)
        self.assertIn("# Liste fictive pour la cabane", text)

    def test_unknown_format_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            file_delivery.deliver_answer_files("text", ("xyz",), 5)

    def test_render_failure_propagates_for_the_caller_to_handle(self) -> None:
        with patch.object(
            file_delivery, "build_project_document", side_effect=RuntimeError("boom")
        ):
            with self.assertRaises(RuntimeError):
                file_delivery.deliver_answer_files(
                    "# Fictional note\n\nBody.", ("docx",), 5
                )


class ContentFailureTests(unittest.TestCase):
    def test_named_content_errors_are_repairable(self) -> None:
        from packages.text_deliverables import TextDeliverableError
        from services.orchestrator.content_recovery import content_failure
        from services.orchestrator.presentation_delivery import DocumentContentError
        from services.orchestrator.project_document_input import (
            DocumentArgumentsError,
        )

        self.assertEqual(
            content_failure(TextDeliverableError("csv_inconsistent_columns")),
            "csv_inconsistent_columns",
        )
        self.assertEqual(
            content_failure(DocumentContentError("failed: x", "title_exceeds_layout")),
            "title_exceeds_layout",
        )
        self.assertIn(
            "content.title",
            content_failure(
                DocumentArgumentsError(
                    "Invalid document arguments. content.title: missing"
                )
            ),
        )

    def test_a_refusal_always_says_what_is_known(self) -> None:
        from services.orchestrator import presentation_delivery as delivery

        trace = (
            'Traceback (most recent call last):\n  File "<string>", line 29, in <module>'
            '\n  File "/opt/x/packages/doc_render/layout.py", line 12, in place\n'
            "    fit(text)\nlib.errors.LayoutError: could not place 'Ada owes 40'\n"
        )
        with self.assertLogs(delivery.__name__, "WARNING") as logs:
            said = delivery.unnamed_failure(trace, 1, ".docx")
            heavy = delivery.unnamed_failure("", -9, ".docx")
            sheet = delivery.unnamed_failure(trace, 1, ".xlsx")
        self.assertTrue(said.startswith("render_error:LayoutError"), said)
        self.assertTrue(heavy.startswith("render_limit"), heavy)
        self.assertIn(delivery.script_route(), sheet)
        self.assertIn("layout.py:12:place", logs.output[0])
        for text in (said, heavy, sheet, *logs.output):
            self.assertNotIn("Ada owes", text)
            self.assertNotIn("/opt/x", text)

    def test_a_formula_left_open_is_refused_by_its_name(self) -> None:
        from packages.doc_render.schema import Content
        from services.orchestrator.presentation_delivery import (
            DocumentContentError,
            build_project_document,
        )

        for formula in ("='Dues", '=IF(B2>1,"late)', "=SUM(B2:B2"):
            table = dict(formulas=True, headers=["a", "b"], rows=[["3", "4"]])
            table["rows"] = [["3", "4", formula]]
            table["headers"] = ["a", "b", "c"]
            content = Content.model_validate(
                dict(title="Dues", sections=[dict(heading="Dues", tables=[table])])
            )
            with self.subTest(formula=formula):
                with self.assertRaises(DocumentContentError) as caught:
                    build_project_document(
                        content, ".xlsx", [], max_bytes=1 << 20, timeout=30
                    )
                self.assertIn("formula", caught.exception.reason)

    def test_other_failures_are_not_retried(self) -> None:
        from services.orchestrator.content_recovery import content_failure

        self.assertEqual(
            content_failure(ValueError("Document verification timed out")), ""
        )
        self.assertEqual(content_failure(RuntimeError("renderer crashed")), "")


class DelimitedBlockTests(unittest.TestCase):
    def test_csv_block_in_a_workbook_answer_becomes_a_table(self) -> None:
        answer = (
            "# Suivi fictif des lectures\n\n"
            "```csv\nTitre;Auteur;Pages lues\nLe Phare;A. Martin;120\n1984;B. Roy;45\n```"
        )
        title, content = file_delivery._office_document(answer)
        self.assertEqual(title, "Suivi fictif des lectures")
        self.assertIn("| Titre | Auteur | Pages lues |", content)
        self.assertIn("| 1984 | B. Roy | 45 |", content)
        self.assertNotIn("```", content)

    def test_code_block_that_is_not_data_stays_text(self) -> None:
        answer = "# Fictional note\n\n```\nprint('hello')\n```"
        _, content = file_delivery._office_document(answer)
        self.assertIn("print('hello')", content)
        self.assertNotIn("|", content)


if __name__ == "__main__":
    unittest.main()
