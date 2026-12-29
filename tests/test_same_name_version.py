"""Publishing under the name of a file this conversation delivered is that
file's next version, whatever the tool's strategy says. Names are invented."""

from __future__ import annotations

from pathlib import PurePosixPath
from types import SimpleNamespace
from typing import Any
import unittest

from services.orchestrator import file_versions
from services.orchestrator.project_document_tools import revision_target

FOLDER = "f1"
EXISTING: dict[str, dict[str, Any]] = {
    FOLDER + "/regatta.xlsx": {},
    FOLDER + "/harbour.xlsx": {},
}


def listed(name: str, folder: str = FOLDER) -> dict[str, Any]:
    return dict(
        name=name,
        file_id="file-" + name,
        folder_id=folder,
        versions=[
            dict(
                number=1,
                version_id="v1",
                created_at="2027-01-04T10:00:00+00:00",
                size_bytes=10,
                sha256="0" * 64,
                made_by=None,
                message=1,
                deliverable_id="d1",
                kept=True,
            )
        ],
        not_applied=[],
        cut=False,
    )


class SameNameTests(unittest.TestCase):
    def target(self, path: str, strategy: str, **tools: Any) -> str | None:
        given = tools.pop("given", [listed("regatta.xlsx")])
        return revision_target(
            SimpleNamespace(
                file_versions=file_versions.given(given, SimpleNamespace()), **tools
            ),
            PurePosixPath(path),
            FOLDER,
            EXISTING,
            strategy,
        )

    def test_the_name_of_a_file_delivered_here_is_its_next_version(self) -> None:
        for strategy in ("created", "regenerated", "edited_in_place"):
            with self.subTest(strategy=strategy):
                self.assertEqual(self.target("regatta.xlsx", strategy), "regatta.xlsx")

    def test_the_name_of_a_file_from_elsewhere_gives_a_new_file(self) -> None:
        self.assertIsNone(self.target("harbour.xlsx", "created"))
        self.assertEqual(self.target("harbour.xlsx", "regenerated"), "harbour.xlsx")
        self.assertIsNone(
            self.target("regatta.xlsx", "created", given=[listed("regatta.xlsx", "f2")])
        )
        self.assertIsNone(self.target("regatta.xlsx", "created", given=[]))

    def test_a_free_name_is_a_new_file(self) -> None:
        self.assertIsNone(self.target("regatta-v2.xlsx", "created"))

    def test_behind_the_chat_nothing_changes(self) -> None:
        self.assertIsNone(self.target("regatta.xlsx", "created", numbered_copies=True))


if __name__ == "__main__":
    unittest.main()
