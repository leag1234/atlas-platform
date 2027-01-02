"""The files attached in a chat reach the Work turn that answers it."""

import base64
import hashlib
import json
import os
from typing import Any
import unittest
from unittest.mock import AsyncMock, patch

from services.orchestrator.chat_work import escalate_to_work
from services.orchestrator.documents import Attachment
from services.orchestrator.interactions import Interaction
from services.orchestrator.request_router import DECISION_KEY, Decision
from services.retrieval.project_file_api import multipart
from test_chat_work_escalation import request

ORG = "123e4567-e89b-12d3-a456-426614174000"
CHAT = "123e4567-e89b-12d3-a456-426614174010"


def attached(name: str, data: bytes, reused: bool = False) -> Attachment:
    return Attachment(
        filename=name, file_data=base64.b64encode(data).decode(), reused=reused
    )


class Projects:
    """The project service, as far as a chat with files needs it."""

    def __init__(self) -> None:
        self.folders: list[dict[str, Any]] = []
        self.files: list[dict[str, Any]] = []
        self.content: dict[str, bytes] = {}
        self.sessions: dict[str, dict[str, Any]] = {}
        self.binding: dict[str, str] | None = None
        self.stale = 0

    async def call(
        self,
        client: object,
        subject: str,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        revision: object = None,
        form: tuple[bytes, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        tail = path.partition("/projects/p/")[2]
        if tail == "folders" and method == "GET":
            return 200, {"items": [dict(folder) for folder in self.folders]}
        if tail == "folders":
            self.folders.append({**(body or {}), "id": "folder", "revision": 0})
            return 201, dict(self.folders[-1])
        if tail.startswith("files?folder_id=folder") and method == "GET":
            return 200, {"items": list(self.files)}
        if tail.startswith("files?folder_id=folder"):
            assert form is not None
            fields, data = multipart(form[0], form[1], False)
            expected = str(self.folders[0]["revision"])
            if self.stale or fields["expected_parent_revision"] != expected:
                self.stale = max(0, self.stale - 1)
                return 409, {"error": "revision_conflict"}
            self.folders[0]["revision"] += 1
            number = str(len(self.files))
            file = {
                "id": "file-" + number,
                "version_id": "version-" + number,
                "relative_path": fields["path"],
                "sha256": hashlib.sha256(data).hexdigest(),
            }
            self.files.append(file)
            self.content[fields["path"]] = data
            return 201, {"file": file}
        if tail == "work-sessions":
            assert body is not None
            name = f"session-{len(self.sessions)}"
            self.sessions[name] = body
            return 201, {"id": name}
        if tail.startswith("work-sessions/"):
            session = self.sessions[tail.partition("/")[2]]
            return 200, {"base_file_versions": session["base_versions"]}
        if tail.startswith("conversations/chat-binding"):
            if self.binding is None:
                return 404, {}
            return 200, {"id": "talk", "revision": 1, "chat_binding": self.binding}
        if tail == "conversations":
            return 201, {"id": "talk", "revision": 0}
        if tail == "conversations/talk":
            assert body is not None
            self.binding = body["chat_binding"]
            return 200, {}
        raise AssertionError((method, path))


class ChatFileTests(unittest.IsolatedAsyncioTestCase):
    async def turn(
        self, projects: Projects, documents: list[Attachment], kind: str = "run"
    ) -> list[str]:
        """One chat turn; the Work sessions it ran in."""
        req = request(
            "Work it out", documents=[document.model_dump() for document in documents]
        )
        req.__dict__["native_chat_id"] = CHAT
        req.__dict__["artifact_owner"] = "someone@example.com"
        req.__dict__[DECISION_KEY] = Decision.model_validate({"kind": kind})
        ran: list[str] = []

        async def work(scoped: object, item: Interaction, **kwargs: Any) -> None:
            ran.append(str(kwargs["session_id"]))
            item.reponse, item.state = "Worked out.", "done"

        where = "services.orchestrator.chat_work."
        with (
            patch.dict(os.environ, {"ATLAS_CHAT_WORK": "1", "ATLAS_MODEL_ROUTER": "1"}),
            patch(where + "work_gate_open", return_value=True),
            patch(
                where + "_identity",
                new=AsyncMock(return_value={"memberships": [{"org_id": ORG}]}),
            ),
            patch(where + "_ensure_scratch_project", new=AsyncMock(return_value="p")),
            patch(where + "_public", new=projects.call),
            patch("services.orchestrator.code_mode.process_work", new=work),
        ):
            handled = await escalate_to_work(req, Interaction())
        self.assertEqual(handled, bool(ran))
        return ran

    async def test_work_starts_from_the_attached_files(self) -> None:
        projects = Projects()
        north, south = b"a,b\r\n1,2\r\n", b"\x00\xff--\r\n\r\nbinary"
        ran = await self.turn(
            projects, [attached("north.csv", north), attached("été.xlsx", south)]
        )
        self.assertEqual(ran, ["session-0"])
        self.assertEqual(projects.content, {"north.csv": north, "été.xlsx": south})
        session = projects.sessions["session-0"]
        self.assertEqual(session["folder_ids"], ["folder"])
        self.assertEqual(
            session["base_versions"],
            [
                {"file_id": "file-0", "version_id": "version-0"},
                {"file_id": "file-1", "version_id": "version-1"},
            ],
        )

    async def test_the_same_files_keep_the_same_workspace(self) -> None:
        projects = Projects()
        await self.turn(projects, [attached("north.csv", b"1")])
        ran = await self.turn(projects, [attached("north.csv", b"1", reused=True)])
        self.assertEqual(ran, ["session-0"])
        self.assertEqual(len(projects.files), 1)

    async def test_a_file_joined_later_is_there_with_the_first(self) -> None:
        projects = Projects()
        await self.turn(projects, [attached("north.csv", b"1")])
        ran = await self.turn(projects, [attached("north.csv", b"2")])
        self.assertEqual(ran, ["session-1"])
        self.assertEqual(projects.content, {"north.csv": b"1", "north-2.csv": b"2"})
        self.assertEqual(len(projects.sessions["session-1"]["base_versions"]), 2)
        assert projects.binding is not None
        self.assertEqual(projects.binding["work_session_id"], "session-1")

    async def test_a_folder_changed_meanwhile_is_read_again(self) -> None:
        projects = Projects()
        projects.stale = 1
        self.assertEqual(
            await self.turn(projects, [attached("north.csv", b"1")]), ["session-0"]
        )

    async def test_an_app_made_from_a_file_is_work_and_a_reading_is_not(self) -> None:
        document = [attached("north.csv", b"1")]
        self.assertEqual(await self.turn(Projects(), document, "app"), ["session-0"])
        self.assertEqual(await self.turn(Projects(), [], "app"), [])
        projects = Projects()
        self.assertEqual(await self.turn(projects, document, "answer"), [])
        self.assertEqual(json.dumps(projects.files), "[]")


if __name__ == "__main__":
    unittest.main()
