"""The change of a project file waits for the person, not the turn: the store
keeps its exact bytes up to seven days, and the person's answer writes them, or
nothing. Real store and routes, on invented files."""

from __future__ import annotations

from datetime import timedelta
import functools
import hashlib
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any
import unittest
from unittest import mock
from uuid import uuid4

import psycopg

from services.orchestrator import (
    examiner_turn,
    file_states,
    waiting_changes,
    work_save,
)
from services.retrieval import project_proposals, project_scoped_api, project_work
from services.retrieval.project_files import ProjectFiles
from services.retrieval.project_scoped_api import store
from services.retrieval.project_work_contract import validate

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_file_versions import FileVersionsTests
import own_tests
from test_project_files import indexing_outcome

TIDES = "port,height\nCalder,4.1\n"
LATER = "port,height\nCalder,4.3\nWren,3.9\n"
LAST = "port,height\nCalder,4.4\n"


class WaitingChangesTests(FileVersionsTests):
    def decide(self, approval: dict[str, Any]) -> None:
        """Nobody is looking: the turn ends with its proposals."""

    def setUp(self) -> None:
        super().setUp()
        self.written("tides.csv", TIDES)

    # ---- a turn, and the person ------------------------------------------------------

    def proposed(self, talk: Any = None, **files: str) -> list[dict[str, Any]]:
        """A turn changes project files in its workspace and ends: what waits."""
        contents = {
            name.replace("_", "."): text.encode() for name, text in files.items()
        }

        def call(tools: Any) -> Any:
            execute = tools.execute

            async def save(*_: Any) -> dict[str, Any]:
                tools.execute = execute
                held = await work_save.project_file_paths(tools.execution)
                report: dict[str, Any] = dict(not_saved=[], modified=[])
                changed = {
                    key: contents[entry["relative_path"]]
                    for key, entry in held.items()
                    if entry["relative_path"] in contents
                }
                report["modified"] = list(changed)
                await work_save.save_modified_files(
                    tools.execution, tools, report, changed
                )
                await waiting_changes.look(tools, report, 0)
                self.said = file_states.lines(
                    report, tools, self.org, self.project, "en"
                )
                self.changes = report.get("changes", [])
                return {}

            tools.execute = save
            return "run_command", {}

        self.turn_of(talk or self.first, call)
        listed = self.listed()
        return [
            item
            for item in listed
            if item["request_id"] == self.turn_id and item["path"] in contents
        ]

    def listed(self, role: str = "editor") -> list[dict[str, Any]]:
        reply = self.request("GET", self.project_path() + "/approvals", role)
        self.assertEqual(reply.status_code, 200, reply.text)
        for item in reply.json()["items"]:
            validate("Proposal", item)
        return list(reply.json()["items"])

    def one(self, item: dict[str, Any], role: str = "editor") -> Any:
        return self.request(
            "GET", self.project_path() + "/approvals/" + item["id"], role
        )

    def answer(
        self,
        item: dict[str, Any],
        allow: bool = True,
        role: str = "editor",
        **more: Any,
    ) -> Any:
        return self.request(
            "POST",
            self.project_path() + "/approvals/" + item["id"] + "/decision",
            role,
            dict(
                dict(allow=allow, action_digest=item["approval"]["action_digest"]),
                **more,
            ),
        )

    def kept(self) -> list[Path]:
        """The bytes the store keeps for what waits."""
        return list(project_proposals.root().glob("orgs/*/projects/*/proposals/*"))

    def reserved(self) -> float:
        with psycopg.connect(self.admin_dsn) as db:
            row = db.execute(
                "SELECT coalesce(sum(r.amount),0) FROM atlas_projects.reservations r "
                "WHERE r.resource='stored_bytes' AND r.state<>'released'"
            ).fetchone()
        assert row is not None
        return float(row[0])

    def audited(self, item: dict[str, Any]) -> list[tuple[str, str]]:
        with psycopg.connect(self.admin_dsn) as db:
            rows = db.execute(
                "SELECT data->'audit_record' FROM atlas_projects.ledger_events "
                "WHERE data->>'approval_id'=%s ORDER BY seq",
                (item["id"],),
            ).fetchall()
        return [(row[0]["phase"], row[0]["outcome"]) for row in rows]

    def later(self, **time: float) -> Any:
        """The store's clock, moved."""
        moved = project_work.now() + timedelta(**time)
        return mock.patch.object(project_work, "now", lambda: moved)

    def test_what_the_examination_found_wrong_is_kept_with_the_change(self) -> None:
        found = [dict(statement="Every port keeps its height", met_before=True)]
        governed = mock.Mock(open_checks=mock.Mock(return_value=found))
        token = examiner_turn.governing.set(governed)
        try:
            (item,) = self.proposed(tides_csv=TIDES + "Wren\n")
        finally:
            examiner_turn.governing.reset(token)
        governed.open_checks.assert_called_once_with(
            hashlib.sha256((TIDES + "Wren\n").encode()).hexdigest()
        )
        self.assertEqual(item["open_checks"], found)
        self.assertEqual(self.one(item).json()["open_checks"], found)
        (clean,) = self.proposed(tides_csv=TIDES + "Wren,3.9\n")
        self.assertEqual(clean["open_checks"], [])

    # ---- accepted --------------------------------------------------------------------

    def test_person_approval_finishes_ingestion_after_commit(self) -> None:
        for unavailable in (False, True):
            content = f"part,count\nwasher,{17 if unavailable else 29}\n"
            (item,) = self.proposed(tides_csv=content)
            with (
                self.subTest(unavailable=unavailable),
                indexing_outcome(self, "tides.csv", unavailable),
            ):
                reply = self.answer(item)
                self.assertEqual(reply.status_code, 200, reply.text)
            self.assertEqual(self.stored("tides.csv")[-1], content.encode())

    def test_accepted_after_the_turn_and_a_restart_of_the_service(self) -> None:
        before = self.reserved()
        (item,) = self.proposed(tides_csv=LATER)
        self.assertEqual(item["state"], "waiting")
        self.assertEqual(self.changes[0]["state"], "awaiting_approval")
        self.assertIn("The change waits for your approval on its card", self.said)
        self.assertIn("/content#atlas-file=waiting)", self.said)
        self.assertEqual(self.stored("tides.csv"), [TIDES.encode()])
        self.assertEqual((item["change"]["added"], item["change"]["removed"]), (2, 1))
        self.assertIn("+Wren,3.9", item["change"]["diff"])
        self.assertEqual(self.reserved(), before + len(LATER))
        content = self.request(
            "GET", self.project_path() + f"/approvals/{item['id']}/content", "editor"
        )
        self.assertEqual(content.content, LATER.encode())
        self.assertIn("attachment", content.headers["content-disposition"])
        self.assertEqual(content.headers["x-content-type-options"], "nosniff")
        # The service starts again: only the database and the disk remain, and
        # the recovery of lost turns runs over them.
        project_scoped_api.store.cache_clear()
        with psycopg.connect(self.admin_dsn) as db:
            db.execute("SELECT atlas_projects.recover_expired_work_leases(NULL)")
        with self.later(days=6, hours=23):
            reply = self.answer(item)
        self.assertEqual(reply.status_code, 200, reply.text)
        validate("ApprovalResult", reply.json())
        self.assertEqual(self.stored("tides.csv"), [TIDES.encode(), LATER.encode()])
        # The card of the current version, given to the turn that proposed it.
        made = reply.json()["deliverable"]
        self.assertEqual(made["turn_id"], item["request_id"])
        self.assertEqual((made["version"]["number"], made["version"]["count"]), (2, 2))
        self.assertEqual(self.one(item).json()["deliverable"]["id"], made["id"])
        self.assertEqual(self.one(item).json()["state"], "allowed")
        self.assertEqual(self.kept(), [])
        self.assertEqual(
            self.audited(item),
            [
                ("request", "pending"),
                ("decision", "allowed"),
                ("execution", "succeeded"),
                ("outcome", "succeeded"),
            ][: len(self.audited(item))],
        )
        self.assertGreaterEqual(len(self.audited(item)), 3)
        # Once: the same answer again writes nothing.
        self.error(self.answer(item), 410, "approval_expired_or_replayed")
        self.assertEqual(len(self.stored("tides.csv")), 2)

    def test_accepted_from_another_session_of_the_same_member(self) -> None:
        (item,) = self.proposed(tides_csv=LATER)
        # Another conversation, another session, a turn of it running.
        other = self.talk()
        self.lease(other)
        self.assertEqual([i["id"] for i in self.listed()], [item["id"]])
        self.assertEqual(self.answer(item).status_code, 200)
        self.assertEqual(self.stored("tides.csv")[-1], LATER.encode())

    def test_a_turn_running_when_the_person_accepts_goes_on(self) -> None:
        (item,) = self.proposed(tides_csv=LATER)
        lease = self.lease(self.first)
        self.assertEqual(self.answer(item).status_code, 200)
        checked = self.turn("check", generation=lease["session"]["lease"]["generation"])
        self.assertEqual(checked.status_code, 200, checked.text)

    def accepted_while_running(self, talk: dict[str, str]) -> int:
        """A change waits; a new session, given the file, is at work when the
        person accepts it: what the check of its turn answers."""
        (item,) = self.proposed(tides_csv=LATER)
        with store(self.app_dsn).scope(
            self.identity("editor"), self.org, self.project
        ) as scope:
            file = ProjectFiles(scope).get("file", item["file_id"])
        opened = self.request(
            "POST",
            self.project_path() + "/work-sessions",
            "editor",
            dict(
                conversation_id=talk["conversation"],
                folder_ids=[file["folder_id"]],
                base_versions=[dict(file_id=file["id"], version_id=file["version_id"])],
            ),
        )
        self.assertEqual(opened.status_code, 201, opened.text)
        lease = self.lease(dict(talk, session=opened.json()["id"]))
        self.assertEqual(self.answer(item).status_code, 200)
        generation = lease["session"]["lease"]["generation"]
        return int(self.turn("check", generation=generation).status_code)

    def test_the_next_session_of_the_conversation_goes_on_too(self) -> None:
        # It started from the very bytes that are accepted.
        self.assertEqual(self.accepted_while_running(self.first), 200)

    def test_a_session_of_another_conversation_sees_the_file_change(self) -> None:
        # As with any other writer of the file.
        self.assertEqual(self.accepted_while_running(self.talk()), 409)

    def test_two_files_are_answered_apart(self) -> None:
        self.written("crew.md", "# Crew\n\nAda.\n")
        items = self.proposed(tides_csv=LATER, crew_md="# Crew\n\nBo.\n")
        self.assertEqual({i["path"] for i in items}, {"tides.csv", "crew.md"})
        self.assertEqual(self.said.count("Proposed: "), 2)
        for item in items:
            self.assertEqual(
                self.answer(item, allow=item["path"] == "crew.md").status_code, 200
            )
        self.assertEqual(self.stored("tides.csv"), [TIDES.encode()])
        self.assertEqual(self.stored("crew.md")[-1], b"# Crew\n\nBo.\n")
        self.assertEqual(self.kept(), [])

    # ---- not written -----------------------------------------------------------------

    def test_declined(self) -> None:
        before = self.reserved()
        (item,) = self.proposed(tides_csv=LATER)
        self.assertEqual(self.answer(item, allow=False).status_code, 200)
        self.assertEqual(self.one(item).json()["state"], "denied")
        self.assertEqual(self.stored("tides.csv"), [TIDES.encode()])
        self.assertEqual((self.kept(), self.reserved()), ([], before))
        self.assertEqual(self.audited(item)[-1], ("decision", "denied"))

    def test_another_member_sees_and_decides_nothing(self) -> None:
        (item,) = self.proposed(tides_csv=LATER)
        for role in ("owner", "viewer"):
            with self.subTest(role=role):
                self.assertEqual(self.listed(role), [])
                self.error(self.one(item, role), 404, "not_found")
        self.error(self.answer(item, role="owner"), 404, "not_found")
        self.error(self.answer(item, role="viewer"), 403, "permission_denied")
        self.error(self.answer(item, action_digest="b" * 64), 403, "approval_required")
        self.assertEqual(self.one(item).json()["state"], "waiting")
        self.assertEqual(self.stored("tides.csv"), [TIDES.encode()])

    def test_the_file_changed_meanwhile(self) -> None:
        (item,) = self.proposed(tides_csv=LATER)
        with store(self.app_dsn).scope(
            self.identity("editor"), self.org, self.project
        ) as scope:
            files = ProjectFiles(scope)
            files.overwrite(files.get("file", item["file_id"]), LAST.encode())
        self.assertEqual(self.one(item).json()["state"], "file_changed")
        self.error(self.answer(item), 409, "revision_conflict")
        self.assertEqual(self.stored("tides.csv"), [TIDES.encode(), LAST.encode()])
        self.assertEqual(self.one(item).json()["state"], "file_changed")
        self.assertEqual(self.kept(), [])

    def test_a_file_that_is_gone_takes_what_waited_for_it(self) -> None:
        before = self.reserved()
        (item,) = self.proposed(tides_csv=LATER)
        with store(self.app_dsn).scope(
            self.identity("editor"), self.org, self.project
        ) as scope:
            files = ProjectFiles(scope)
            revision = files.get("file", item["file_id"])["revision"]
            files.delete_file(item["file_id"], f'"{revision}"', None, by_hand=True)
        self.assertEqual(self.listed()[0]["state"], "file_changed")
        self.assertEqual((self.kept(), self.reserved()), ([], before))

    def test_the_rules_or_the_rights_changed_meanwhile(self) -> None:
        for name, statement in {
            "rights": "UPDATE atlas_projects.grants SET revision=revision+1",
            "policy": "UPDATE atlas_projects.organizations SET revision=revision+1",
        }.items():
            with self.subTest(changed=name):
                (item,) = self.proposed(tides_csv=LATER)
                with psycopg.connect(self.admin_dsn) as db:
                    db.execute(statement)
                if name == "policy":
                    # The person signs in again under the new rules.
                    self.identity = functools.partial(  # type: ignore[method-assign]
                        self.identity, policy_revision=1
                    )
                self.assertEqual(self.one(item).json()["state"], "rights_changed")
                self.error(self.answer(item), 403, "policy_denied")
                self.assertEqual(self.stored("tides.csv"), [TIDES.encode()])
                self.assertEqual(self.kept(), [])

    def test_expired_after_seven_days(self) -> None:
        before = self.reserved()
        (first,) = self.proposed(tides_csv=LATER)
        with self.later(days=7, seconds=1):
            self.error(self.answer(first), 410, "approval_expired_or_replayed")
            self.assertEqual(self.one(first).json()["state"], "expired")
        self.assertEqual(self.stored("tides.csv"), [TIDES.encode()])
        self.assertEqual((self.kept(), self.reserved()), ([], before))
        self.assertEqual(self.audited(first)[-1], ("outcome", "expired"))
        # Listed by nobody, answered by nobody: the scheduler's pass frees it.
        self.proposed(tides_csv=LATER)
        with (
            self.later(days=9),
            mock.patch.object(project_proposals, "_swept", [0.0]),
        ):
            self.assertEqual(project_proposals.sweep(), 1)
            self.assertEqual(self.kept(), [])
            self.assertEqual(self.listed()[0]["state"], "expired")
        self.assertEqual(self.reserved(), before)

    # ---- one per file, and bounded -----------------------------------------------------

    def test_a_newer_proposal_takes_the_place_of_the_older(self) -> None:
        (first,) = self.proposed(tides_csv=LATER)
        # The same bytes asked again: the turn that asked last has the card.
        (again,) = self.proposed(tides_csv=LATER)
        self.assertEqual(self.one(first).json()["state"], "replaced")
        self.assertEqual(self.one(again).json()["state"], "waiting")
        self.assertEqual(len(self.kept()), 1)
        (second,) = self.proposed(tides_csv=LAST)
        self.assertEqual(self.one(again).json()["state"], "replaced")
        self.assertEqual(len(self.kept()), 1)
        self.error(self.answer(first), 410, "approval_expired_or_replayed")
        self.assertEqual(self.answer(second).status_code, 200)
        self.assertEqual(self.stored("tides.csv"), [TIDES.encode(), LAST.encode()])

    def test_the_next_session_asks_again_for_a_change_that_waits(self) -> None:
        """A return to an earlier version, asked twice before the click: the
        second turn runs in a session of its own, and gives the card again."""
        (first,) = self.proposed(tides_csv=LATER)
        self.assertEqual(self.answer(first).status_code, 200)
        (back,) = self.proposed(tides_csv=TIDES)
        opened = self.request(
            "POST",
            self.project_path() + "/work-sessions",
            "editor",
            dict(
                conversation_id=self.first["conversation"],
                folder_ids=[self.folder_of(back)],
                base_versions=[],
            ),
        )
        self.assertEqual(opened.status_code, 201, opened.text)
        (again,) = self.proposed(
            dict(self.first, session=opened.json()["id"]), tides_csv=TIDES
        )
        self.assertNotEqual(again["request_id"], back["request_id"])
        self.assertEqual(self.one(back).json()["state"], "replaced")
        self.assertIn("The change waits for your approval on its card", self.said)
        self.assertEqual(self.answer(again).status_code, 200)
        self.assertEqual(
            self.stored("tides.csv"),
            [TIDES.encode(), LATER.encode(), TIDES.encode()],
        )
        self.assertEqual(self.kept(), [])

    def folder_of(self, item: dict[str, Any]) -> str:
        with store(self.app_dsn).scope(
            self.identity("editor"), self.org, self.project
        ) as scope:
            return str(ProjectFiles(scope).get("file", item["file_id"])["folder_id"])

    def test_the_file_put_back_as_it_is_withdraws_the_change(self) -> None:
        (item,) = self.proposed(tides_csv=LATER)

        def call(tools: Any) -> Any:
            execute = tools.execute

            async def undo(*_: Any) -> dict[str, Any]:
                tools.execute = execute
                await waiting_changes.withdraw(
                    tools, "tides.csv", item["file_id"], TIDES.encode()
                )
                return {}

            tools.execute = undo
            return "run_command", {}

        self.turn_of(self.first, call)
        self.assertEqual(self.one(item).json()["state"], "replaced")
        self.assertEqual(self.kept(), [])

    def test_what_waits_is_bounded(self) -> None:
        self.written("crew.md", "# Crew\n\nAda.\n")
        with mock.patch.object(project_proposals, "MAX_WAITING", 1):
            self.proposed(tides_csv=LATER)
            self.assertEqual(self.proposed(crew_md="# Crew\n\nBo.\n"), [])
        self.assertIn("could not be written", self.said)
        self.assertEqual(len(self.kept()), 1)

    # ---- the live wait -----------------------------------------------------------------

    def test_a_person_who_is_looking_answers_within_the_turn(self) -> None:
        def answered(approval: dict[str, Any]) -> None:
            self.assertEqual(
                self.answer(dict(id=approval["id"], approval=approval)).status_code, 200
            )

        self.decide = answered  # type: ignore[method-assign]
        self.proposed(tides_csv=LATER)
        self.assertEqual(self.said, "")
        self.assertEqual(self.changes[0]["state"], "applied")
        self.assertEqual(self.stored("tides.csv")[-1], LATER.encode())

    # ---- what keeps its short approval ---------------------------------------------------

    def test_a_deletion_still_expires_in_two_minutes(self) -> None:
        lease = self.lease(self.first)
        with store(self.app_dsn).scope(
            self.identity("editor"), self.org, self.project
        ) as scope:
            files = ProjectFiles(scope)
            (file,) = (
                f for f in files.listing("file") if f["relative_path"] == "tides.csv"
            )
        fence = dict(
            session_id=self.session["id"],
            request_id=self.turn_id,
            generation=lease["session"]["lease"]["generation"],
        )
        reply = self.broker(
            "approvals",
            dict(
                fence,
                approver_member_id=self.members["editor"],
                action_kind="delete",
                effects=dict(
                    file_id=file["id"],
                    base_version=file["version_id"],
                    revision=file["revision"],
                ),
                destination=dict(kind="server", ref=self.project),
                maximum_bytes=0,
            ),
        )
        self.assertEqual(reply.status_code, 200, reply.text)
        approval = reply.json()
        self.assertEqual(approval["decision"], "pending")
        self.assertEqual(self.listed(), [])
        with self.later(seconds=121):
            self.error(
                self.answer(dict(id=approval["id"], approval=approval)),
                410,
                "approval_expired_or_replayed",
            )
        # Only the overwrite of a project file can be kept.
        kept = dict(
            fence,
            effects=dict(
                file_id=file["id"],
                base_version=file["version_id"],
                revision=file["revision"],
            ),
            strategy="edited_in_place",
            source_version_ids=[],
            content="",
        )
        self.assertEqual(self.broker("propose", kept).status_code, 422)


class LookTests(unittest.IsolatedAsyncioTestCase):
    """The live wait: one for the turn, short, and none without a proposal."""

    async def test_one_wait_for_all_the_files_of_the_turn(self) -> None:
        clock = [0.0]

        async def sleep(seconds: float) -> None:
            clock[0] += seconds

        listed = [dict(id=str(uuid4()), state="waiting") for _ in range(3)]
        tools = SimpleNamespace(
            emit=mock.AsyncMock(),
            execution=SimpleNamespace(
                check=mock.AsyncMock(),
                broker=SimpleNamespace(
                    public=mock.AsyncMock(return_value=(200, {"items": listed}))
                ),
            ),
        )
        with (
            mock.patch("asyncio.sleep", sleep),
            mock.patch("time.monotonic", lambda: clock[0]),
        ):
            await waiting_changes.look(tools, {}, 300)
            self.assertEqual(clock[0], 0.0)
            tools.waiting_changes = {
                str(number): waiting_changes.Waiting(
                    str(number), dict(id=item["id"]), b""
                )
                for number, item in enumerate(listed)
            }
            await waiting_changes.look(tools, {}, 300)
            self.assertEqual(clock[0], waiting_changes.LOOK_SECONDS)
            clock[0] = 0.0
            await waiting_changes.look(tools, {}, 2)
            self.assertEqual(clock[0], 2.0)


load_tests = own_tests.only_own(__name__)
