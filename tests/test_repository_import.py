"""Public repository registration, immutable approval, tenant isolation and replay."""

import json
import os
import unittest
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import test_project_forge as forge_tests
import test_project_isolation as isolation
from services.retrieval.project_files import ProjectFiles
from services.retrieval.project_scoped_api import store


class RepositoryImportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        isolation.ProjectIsolationTests.setUpClass()
        cls.addClassCleanup(isolation.ProjectIsolationTests.doClassCleanups)

    def setUp(self) -> None:
        fixture = forge_tests.ProjectForgeTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        self.case = fixture.case
        with store(self.case.app_dsn).scope(
            self.case.identity("editor"), self.case.org, self.case.project
        ) as scope:
            self.folder = ProjectFiles(scope).folder(
                dict(name="Import", locality="server", model_use="allow")
            )
        config = patch.dict(
            os.environ,
            {
                "ATLAS_FORGE_CONNECTORS": json.dumps(
                    {
                        fixture.connector: {
                            "forge": "github",
                            "remote_ref": fixture.repository["remote_ref"],
                            "api_url": "https://forge.example/api",
                            "repository": "org/demo",
                            "token_env": "ATLAS_FORGE_TOKEN_TEST",
                        }
                    }
                )
            },
        )
        config.start()
        self.addCleanup(config.stop)
        factory = patch(
            "services.retrieval.project_repository_import.configured_adapter",
            return_value=fixture.adapter,
        )
        factory.start()
        self.addCleanup(factory.stop)
        metadata = patch.object(
            fixture.adapter, "request", return_value={"default_branch": "main"}
        )
        metadata.start()
        self.addCleanup(metadata.stop)
        self.data = dict(
            folder_id=self.folder["id"],
            connector_id=fixture.connector,
            remote_ref=fixture.repository["remote_ref"],
        )
        self.path = self.case.project_path() + "/repositories"

    def pending(self) -> dict[str, Any]:
        result = self.case.request(
            "POST", self.path + "/import-approvals", "editor", self.data
        )
        self.assertEqual(result.status_code, 201, result.text)
        return dict(result.json())

    def allow(self, approval: dict[str, Any]) -> Any:
        return self.case.request(
            "POST",
            self.case.project_path() + "/approvals/" + approval["id"] + "/decision",
            "editor",
            dict(allow=True, action_digest=approval["action_digest"]),
        )

    def test_connector_listing_is_allowlisted_and_safe(self) -> None:
        result = self.case.request("GET", self.path + "/connectors", "viewer")
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(
            result.json(),
            {
                "items": [
                    {
                        "id": self.fixture.connector,
                        "forge": "github",
                        "remote_ref": self.fixture.repository["remote_ref"],
                        "repository": "org/demo",
                    }
                ],
                "next_cursor": None,
            },
        )

    def test_public_import_requires_exact_decision_and_consumes_once(self) -> None:
        approval = self.pending()
        request = dict(self.data, approval_id=approval["id"])
        self.case.error(
            self.case.request("POST", self.path, "editor", request),
            403,
            "approval_required",
        )
        self.assertEqual(self.allow(approval).status_code, 200)
        self.case.error(
            self.case.request(
                "POST",
                self.path,
                "editor",
                dict(request, remote_ref="https://other.example/a.git"),
            ),
            403,
            "approval_required",
        )
        result = self.case.request("POST", self.path, "editor", request)
        self.assertEqual(result.status_code, 201, result.text)
        self.assertEqual(result.json()["base_commit"], self.fixture.remote.base)
        self.case.error(
            self.case.request("POST", self.path, "editor", request),
            410,
            "approval_expired_or_replayed",
        )

    def test_denial_expiry_member_and_project_binding(self) -> None:
        approval = self.pending()
        decision = (
            self.case.project_path() + "/approvals/" + approval["id"] + "/decision"
        )
        self.case.error(
            self.case.request(
                "POST",
                decision,
                "owner",
                dict(allow=True, action_digest=approval["action_digest"]),
            ),
            404,
            "not_found",
        )
        self.case.error(
            self.case.request(
                "POST", decision, "editor", dict(allow=True, action_digest="0" * 64)
            ),
            403,
            "approval_required",
        )
        with store(self.case.app_dsn).scope(
            self.case.identity("editor"), self.case.org, self.case.project
        ) as scope:
            from services.retrieval.project_work import Work

            approval["expires_at"] = "2020-01-01T00:00:00Z"
            Work(scope).update_approval(approval)
        self.case.error(self.allow(approval), 410, "approval_expired_or_replayed")
        self.case.error(
            self.case.request(
                "POST", self.path, "editor", dict(self.data, approval_id=str(uuid4()))
            ),
            404,
            "not_found",
        )

    def test_work_forge_snapshot_is_immutable_and_fenced(self) -> None:
        import base64
        import hashlib
        from services.retrieval.project_scoped_api import execution_dispatch
        from services.retrieval.project_forge import run_operation

        conversation = self.case.request(
            "POST",
            self.case.project_path() + "/conversations",
            "editor",
            dict(title="Independent forge fixture"),
        ).json()
        session_response = self.case.request(
            "POST",
            self.case.project_path() + "/work-sessions",
            "editor",
            dict(
                conversation_id=conversation["id"],
                folder_ids=[self.fixture.repository["folder_id"]],
                base_versions=[
                    dict(
                        file_id=self.fixture.file["id"],
                        version_id=self.fixture.file["version_id"],
                    )
                ],
            ),
        )
        self.assertEqual(session_response.status_code, 201, session_response.text)
        session = session_response.json()
        identity = self.case.identity("editor", self.case.project)
        request = str(uuid4())

        def call(operation: str, data: dict[str, Any]) -> Any:
            return execution_dispatch(
                identity, operation, json.dumps(data).encode(), str(uuid4())
            )[1]

        acquired = call(
            "acquire",
            dict(
                session_id=session["id"],
                request_id=request,
                expected_revision=session["revision"],
                storage_bytes=0,
            ),
        )
        fence = dict(
            session_id=session["id"],
            request_id=request,
            generation=acquired["session"]["lease"]["generation"],
        )
        content = self.fixture.content
        digest = hashlib.sha256(content).hexdigest()
        action = dict(
            kind="commit",
            base_commit=self.fixture.remote.base,
            target_branch="main",
            change_digest=digest,
            snapshot=dict(id=str(uuid4()), sha256=digest),
            parameters=dict(message="Approved snapshot"),
        )
        pending = call(
            "forge",
            dict(
                fence,
                operation="issue",
                action=action,
                snapshot_content=base64.b64encode(content).decode(),
            ),
        )
        self.assertEqual(pending["approval"]["session_id"], session["id"])
        self.assertEqual(self.allow(pending["approval"]).status_code, 200)
        with self.assertRaises(Exception) as denied:
            call(
                "forge",
                dict(
                    fence,
                    generation=fence["generation"] + 1,
                    operation="execute",
                    operation_id=pending["operation_id"],
                ),
            )
        self.assertEqual(getattr(denied.exception, "status", None), 409)
        sent = call(
            "forge",
            dict(fence, operation="execute", operation_id=pending["operation_id"]),
        )
        self.assertEqual(sent["state"], "running")
        run_operation(store(self.case.app_dsn), identity, pending["operation_id"])
        result = call(
            "forge",
            dict(fence, operation="status", operation_id=pending["operation_id"]),
        )
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(
            self.fixture.remote.git("show", "main:hello.txt"), "Approved bytes"
        )
        with self.assertRaises(Exception) as replay:
            call(
                "forge",
                dict(fence, operation="execute", operation_id=pending["operation_id"]),
            )
        self.assertEqual(getattr(replay.exception, "status", None), 410)

    def test_the_cost_of_a_turn_is_changed_by_the_operator_for_who_follows_it(
        self,
    ) -> None:
        from services.retrieval.project_install import set_turn_cost
        import psycopg

        def limits() -> tuple[float, float, int]:
            with psycopg.connect(self.case.admin_dsn) as db:
                row = db.execute(
                    "SELECT (i.ceilings#>>'{quotas,per_turn,cost_eur}')::float,(o.policy#>>'{quotas,per_turn,cost_eur}')::float,o.revision FROM atlas_projects.installation i, atlas_projects.organizations o WHERE o.org_id=%s",
                    (self.case.org,),
                ).fetchone()
            assert row is not None
            return row[0], row[1], row[2]

        def organization(cost: float) -> None:
            with psycopg.connect(self.case.admin_dsn) as db:
                db.execute(
                    "UPDATE atlas_projects.organizations SET policy=jsonb_set(policy,'{quotas,per_turn,cost_eur}',to_jsonb(%s::float)) WHERE org_id=%s",
                    (cost, self.case.org),
                )

        first = limits()[0]
        organization(first)
        before = limits()
        with self.assertRaises(ValueError):
            set_turn_cost(self.case.app_dsn, first - 0.5)
        self.assertEqual(limits(), before)
        previous, changed = set_turn_cost(self.case.admin_dsn, first - 0.5)
        self.assertEqual((previous, changed > 0), (first, True))
        changed_to = (first - 0.5, first - 0.5, before[2] + 1)
        self.assertEqual(limits(), changed_to)
        # The same value again changes nothing.
        self.assertEqual(
            set_turn_cost(self.case.admin_dsn, changed_to[0]), (changed_to[0], 0)
        )
        self.assertEqual(limits(), changed_to)
        # An organization that chose its own limit keeps it.
        organization(first / 2)
        set_turn_cost(self.case.admin_dsn, first)
        self.assertEqual(limits()[:2], (first, first / 2))
        with self.assertRaises(ValueError):
            set_turn_cost(self.case.admin_dsn, -1.0)

    def test_connector_enrollment_requires_operator_and_does_not_grant_org_use(
        self,
    ) -> None:
        from services.retrieval.project_install import allow_forge_connector
        import psycopg

        connector = str(uuid4())
        with self.assertRaises(ValueError):
            allow_forge_connector(self.case.app_dsn, connector)
        allow_forge_connector(self.case.admin_dsn, connector)
        allow_forge_connector(self.case.admin_dsn, connector)
        with psycopg.connect(self.case.admin_dsn) as db:
            row = db.execute(
                "SELECT ceilings FROM atlas_projects.installation"
            ).fetchone()
            self.assertIsNotNone(row)
            assert row is not None
            self.assertEqual(row[0]["connector_allowlist"].count(connector), 1)
            row = db.execute(
                "SELECT policy FROM atlas_projects.organizations WHERE org_id=%s",
                (self.case.org,),
            ).fetchone()
            self.assertIsNotNone(row)
            assert row is not None
            self.assertNotIn(connector, row[0]["connector_allowlist"])


class ModelCeilingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        isolation.ProjectIsolationTests.setUpClass()
        cls.addClassCleanup(isolation.ProjectIsolationTests.doClassCleanups)

    def setUp(self) -> None:
        self.case = isolation.ProjectIsolationTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)

    def snapshot(self) -> tuple[Any, Any, Any]:
        import psycopg

        with psycopg.connect(self.case.admin_dsn) as db:
            return (
                db.execute("SELECT * FROM atlas_projects.installation").fetchall(),
                db.execute(
                    "SELECT * FROM atlas_projects.organizations ORDER BY org_id"
                ).fetchall(),
                db.execute("SELECT * FROM atlas_projects.audit ORDER BY id").fetchall(),
            )

    def organization(self, org: str) -> tuple[dict[str, Any], int]:
        import psycopg

        with psycopg.connect(self.case.admin_dsn) as db:
            row = db.execute(
                "SELECT policy,revision FROM atlas_projects.organizations WHERE org_id=%s",
                (org,),
            ).fetchone()
        assert row is not None
        return row[0], row[1]

    def customize(self, **amounts: float) -> None:
        import psycopg
        from psycopg.types.json import Jsonb

        policy, _ = self.organization(self.case.other_org)
        policy["quotas"].update(amounts)
        policy["quotas"]["per_turn"]["cost_eur"] = 1.0
        with psycopg.connect(self.case.admin_dsn) as db:
            db.execute(
                "UPDATE atlas_projects.organizations SET policy=%s WHERE org_id=%s",
                (Jsonb(policy), self.case.other_org),
            )

    def test_each_amount_updates_followers_once_and_audits(self) -> None:
        import psycopg
        from services.retrieval.project_install import set_ceilings

        self.customize(daily_model_eur=35.0, monthly_model_eur=80.0)
        own = self.organization(self.case.other_org)
        for name, value, audit in (
            ("turn", 2.5, "installation_turn_cost_changed"),
            ("daily", 60.0, "installation_daily_ceiling_changed"),
            ("monthly", 160.0, "installation_monthly_ceiling_changed"),
        ):
            with self.subTest(amount=name):
                before, revision = self.organization(self.case.org)
                expected = json.loads(json.dumps(before))
                quotas = expected["quotas"]
                if name == "turn":
                    previous = quotas["per_turn"]["cost_eur"]
                    quotas["per_turn"]["cost_eur"] = value
                else:
                    previous = quotas[name + "_model_eur"]
                    quotas[name + "_model_eur"] = value
                result = set_ceilings(self.case.admin_dsn, **{name + "_eur": value})
                self.assertEqual(result, {name: (previous, 1)})
                self.assertEqual(
                    self.organization(self.case.org), (expected, revision + 1)
                )
                self.assertEqual(self.organization(self.case.other_org), own)
                with psycopg.connect(self.case.admin_dsn) as db:
                    self.assertEqual(
                        db.execute(
                            "SELECT ceilings FROM atlas_projects.installation"
                        ).fetchone(),
                        (expected,),
                    )
                    self.assertEqual(
                        db.execute(
                            "SELECT count(*) FROM atlas_projects.audit WHERE kind=%s AND org_id=%s AND member_id=%s",
                            (audit, self.case.org, self.case.admin),
                        ).fetchone(),
                        (1,),
                    )
                state = self.snapshot()
                self.assertEqual(
                    set_ceilings(self.case.admin_dsn, **{name + "_eur": value}),
                    {name: (value, 0)},
                )
                self.assertEqual(self.snapshot(), state)

    def test_the_time_of_a_command_follows_the_same_rules(self) -> None:
        from services.retrieval.project_install import set_ceilings

        before = self.organization(self.case.org)[0]["quotas"]["per_turn"]
        was = before["command_seconds"]
        self.assertEqual(
            set_ceilings(self.case.admin_dsn, command_seconds=77),
            {"command": (was, 2)},
        )
        after = self.organization(self.case.org)[0]["quotas"]["per_turn"]
        self.assertEqual(after, {**before, "command_seconds": 77})
        state = self.snapshot()
        for refused in (0, 1_000_000):
            with self.assertRaisesRegex(ValueError, "Invalid limits"):
                set_ceilings(self.case.admin_dsn, command_seconds=refused)
        self.assertEqual(self.snapshot(), state)

    def test_invalid_amounts_and_ordering_write_nothing(self) -> None:
        from services.retrieval.project_install import set_ceilings
        import psycopg

        execute = psycopg.Connection.execute
        writes: list[str] = []

        def recorded(db: Any, query: Any, *args: Any, **kwargs: Any) -> Any:
            if str(query).split()[0] in {"UPDATE", "INSERT", "DELETE"}:
                writes.append(str(query))
            return execute(db, query, *args, **kwargs)

        state = self.snapshot()
        for amounts, message in (
            ({"daily_eur": 101.0}, "daily_model_eur.*monthly_model_eur"),
            ({"monthly_eur": 99.0}, "daily_model_eur.*monthly_model_eur"),
            ({"daily_eur": 2.0}, "turn.*daily_model_eur"),
            ({"turn_eur": 2.5, "daily_eur": 2.0}, "turn.*daily_model_eur"),
            ({"turn_eur": -1.0}, "Invalid limits"),
            ({"daily_eur": float("nan")}, "Invalid limits"),
            ({"monthly_eur": float("inf")}, "Invalid limits"),
            ({"turn_eur": 3.5}, "Invalid limits"),
        ):
            with self.subTest(amounts=amounts):
                with patch.object(psycopg.Connection, "execute", recorded):
                    with self.assertRaisesRegex(ValueError, message):
                        set_ceilings(self.case.admin_dsn, **amounts)
                self.assertEqual(writes, [])
                self.assertEqual(self.snapshot(), state)

    def test_incoherent_follower_is_rejected_before_any_write(self) -> None:
        from services.retrieval.project_install import set_ceilings
        import psycopg

        self.customize(daily_model_eur=100.0, monthly_model_eur=120.0)
        state = self.snapshot()
        execute = psycopg.Connection.execute
        queries: list[str] = []

        def recorded(db: Any, query: Any, *args: Any, **kwargs: Any) -> Any:
            queries.append(str(query).split()[0])
            return execute(db, query, *args, **kwargs)

        with patch.object(psycopg.Connection, "execute", recorded):
            with self.assertRaisesRegex(
                ValueError, "daily_model_eur.*monthly_model_eur"
            ):
                set_ceilings(self.case.admin_dsn, daily_eur=130.0, monthly_eur=180.0)
        self.assertNotIn("UPDATE", queries)
        self.assertNotIn("INSERT", queries)
        self.assertEqual(self.snapshot(), state)

    def test_non_operator_cannot_change_any_amount(self) -> None:
        from services.retrieval.project_install import set_ceilings

        state = self.snapshot()
        for name, value in (("turn", 2.0), ("daily", 80.0), ("monthly", 140.0)):
            with self.subTest(amount=name):
                with self.assertRaisesRegex(ValueError, "database operator"):
                    set_ceilings(self.case.app_dsn, **{name + "_eur": value})
                self.assertEqual(self.snapshot(), state)

    def test_cli_batch_and_legacy_option_report_only_amounts_and_counts(self) -> None:
        from contextlib import redirect_stdout, redirect_stderr
        from io import StringIO
        from services.retrieval.project_install import main

        def run(*arguments: str) -> dict[str, Any]:
            output = StringIO()
            with (
                patch.dict(os.environ, ATLAS_RETRIEVAL_DSN=self.case.admin_dsn),
                patch("sys.argv", ["project_install", *arguments]),
                redirect_stdout(output),
            ):
                main()
            return dict(json.loads(output.getvalue()))

        self.assertEqual(
            run("--turn-cost-eur", "2.5"),
            {"previous_eur": 3.0, "new_eur": 2.5, "organizations_changed": 2},
        )
        result = run(
            "--turn-cost-eur", "0", "--daily-model-eur", "0", "--monthly-model-eur", "0"
        )
        self.assertEqual(
            result,
            {
                name: {"previous_eur": old, "new_eur": 0.0, "organizations_changed": 2}
                for name, old in (("turn", 2.5), ("daily", 100.0), ("monthly", 100.0))
            },
        )
        policy, revision = self.organization(self.case.org)
        self.assertEqual(revision, 2)
        self.assertEqual(policy["quotas"]["per_turn"]["cost_eur"], 0.0)
        self.assertEqual(policy["quotas"]["daily_model_eur"], 0.0)
        self.assertEqual(policy["quotas"]["monthly_model_eur"], 0.0)
        state = self.snapshot()
        error = StringIO()
        with redirect_stderr(error), self.assertRaises(SystemExit) as refused:
            run("--daily-model-eur", "1")
        self.assertEqual(refused.exception.code, 2)
        self.assertIn("daily_model_eur", error.getvalue())
        self.assertNotIn(self.case.admin_dsn, error.getvalue())
        self.assertNotIn(self.case.org, error.getvalue())
        self.assertEqual(self.snapshot(), state)
