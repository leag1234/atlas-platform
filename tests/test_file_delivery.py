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


if __name__ == "__main__":
    unittest.main()
