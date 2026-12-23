"""The account menu shows the version and build this instance runs."""

from __future__ import annotations

import unittest
from unittest import mock

from fastapi.testclient import TestClient

from services.orchestrator import running_version


class RunningVersion(unittest.TestCase):
    def tearDown(self) -> None:
        running_version.running.cache_clear()

    def answers(self, outputs: dict[str, str]) -> dict[str, str]:
        def git(*args: str) -> str:
            return outputs.get(args[0], "")

        running_version.running.cache_clear()
        with mock.patch.object(running_version, "_git", git):
            return running_version.running()

    def test_the_release_tag_is_the_build(self) -> None:
        got = self.answers(
            {"rev-parse": "1a2b3c4d", "tag": "stable-20990101-001\nstable-20990101-002"}
        )
        self.assertEqual(got["build"], "stable-20990101-002")
        self.assertEqual(got["commit"], "1a2b3c4d")
        self.assertRegex(got["version"], r"^\d+\.\d+")

    def test_without_a_tag_the_commit_is_the_build(self) -> None:
        self.assertEqual(self.answers({"rev-parse": "1a2b3c4d"})["build"], "1a2b3c4d")

    def test_the_route_answers_without_caching(self) -> None:
        from services.orchestrator.chat_api import app

        running_version.running.cache_clear()
        with mock.patch.object(running_version, "_git", lambda *args: ""):
            reply = TestClient(app).get("/api/atlas/version")
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(set(reply.json()), {"version", "build", "commit"})
        self.assertEqual(reply.headers["cache-control"], "no-cache")


if __name__ == "__main__":
    unittest.main()
