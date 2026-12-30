"""The index of a source is read once per search, however many passages it has."""

from __future__ import annotations

import unittest
from typing import Any
from unittest import mock

from services.retrieval import project_memory_search


def indexed(version: str, count: int) -> dict[str, Any]:
    return dict(
        id="index-" + version,
        embedding_revision="r1",
        chunks=[
            dict(
                chunk_id=f"{version}-{i}",
                file_id="file-" + version,
                version_id=version,
                locator=dict(kind="lines", start=i, end=i),
                text=f"{version} crate {i} of lemons",
                source=version + ".csv",
            )
            for i in range(count)
        ],
        vectors=[[float(i + 1), 1.0] for i in range(count)],
    )


class ReadsTests(unittest.TestCase):
    def searched(
        self, records: dict[str, dict[str, Any]], rank: Any
    ) -> tuple[list[str], tuple[list[dict[str, Any]], list[dict[str, Any]]]]:
        read: list[str] = []

        class Documents:
            def __init__(self, files: Any) -> None: ...

            def derived(self, version: str) -> dict[str, Any]:
                read.append(version)
                return records[version]

        files = mock.Mock()
        files.scope.role = "viewer"
        passages = [c for r in records.values() for c in r["chunks"]]
        with (
            mock.patch.dict("os.environ", ATLAS_GATEWAY_URL="http://127.0.0.1:1"),
            mock.patch.object(
                project_memory_search, "ScopedProjectDocuments", Documents
            ),
            mock.patch.object(project_memory_search, "rank_scored", rank),
        ):
            return read, project_memory_search.search(files, "lemons", passages, [])

    def test_one_read_per_source_and_the_right_vector_for_each_passage(self) -> None:
        records = {"quay": indexed("quay", 400), "dock": indexed("dock", 3)}
        given: list[Any] = []

        def rank(_: str, chunks: list[Any], __: Any) -> list[tuple[Any, float]]:
            given.extend(chunks)
            return [(chunk, 1.0) for chunk in reversed(chunks)]

        read, (passages, memories) = self.searched(records, rank)

        self.assertEqual(sorted(read), ["dock", "quay"])
        self.assertEqual(len(given), 403)
        for chunk in given:
            record = records[chunk.doc_id]
            self.assertEqual(chunk.embedding, record["vectors"][chunk.position])
            self.assertEqual(chunk.text, record["chunks"][chunk.position]["text"])
        self.assertEqual(passages[0]["chunk_id"], "dock-2")
        self.assertEqual((len(passages), memories), (8, []))

    def test_missing_vectors_are_computed_once_per_source(self) -> None:
        record = dict(indexed("quay", 50), vectors=[])
        embed = mock.Mock(return_value=([[1.0, 2.0]] * 50, "r2"))
        with mock.patch.object(project_memory_search.AuditedGateway, "embed", embed):
            read, _ = self.searched(
                {"quay": record}, lambda _, chunks, __: [(c, 1.0) for c in chunks]
            )
        self.assertEqual((read, embed.call_count), (["quay"], 1))


if __name__ == "__main__":
    unittest.main()
