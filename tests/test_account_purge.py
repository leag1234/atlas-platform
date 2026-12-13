import base64
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from packages.user_memory import MemoryWrite
from services.orchestrator.account_purge import PurgeError, purge_member_data
from services.orchestrator.api_keys import Store
from services.orchestrator.artifact_store import create as create_artifact
from services.orchestrator.conversation_privacy import connection as privacy_connection
from services.orchestrator.daily_budget import DailyLedger
from services.orchestrator.request_owners import record as record_owner
from services.retrieval.connector_store import BrokerStore
from services.retrieval.user_memory import UserMemory


class AccountPurgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.member = "k-0123456789abcdef"
        self.other = "k-fedcba9876543210"
        self.email = "fictional.member@example.invalid"
        self.other_email = "other.member@example.invalid"
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "ATLAS_DATA_DIR": str(self.root),
                    "ATLAS_IMAGE_DIR": str(self.root / "generated-images"),
                    "ATLAS_USER_MEMORY_DB": str(self.root / "user-memory.sqlite"),
                    "ATLAS_MCP_BROKER_DB": str(self.root / "connectors.sqlite"),
                    "ATLAS_MCP_BROKER_KEY": base64.b64encode(b"k" * 32).decode(),
                    "ATLAS_API_KEYS_DB": str(self.root / "keys.sqlite"),
                    "ATLAS_API_KEY_PEPPER": "test-pepper-" * 4,
                    "ATLAS_PROJECT_DSN": "",
                    "ATLAS_WEBUI_URL": "",
                    "ATLAS_WEBUI_ADMIN_TOKEN": "",
                },
                clear=True,
            )
        )

    def test_purges_target_stores_and_preserves_other_member(self) -> None:
        store = self.seed_stores()
        with patch(
            "services.orchestrator.account_purge._purge_projects",
            side_effect=self.assert_project_member,
        ):
            with patch(
                "services.orchestrator.account_purge.configured_store",
                return_value=store,
            ):
                with patch(
                    "services.orchestrator.account_purge._purge_open_webui",
                    side_effect=self.assert_open_webui_email,
                ):
                    purge_member_data(self.member, self.email)
        self.assert_target_removed()
        self.assert_other_preserved()

    def test_partial_failure_reports_remaining_stores(self) -> None:
        store = self.seed_stores()
        with patch(
            "services.orchestrator.account_purge._purge_projects",
            side_effect=OSError("project_store_unavailable"),
        ):
            with patch(
                "services.orchestrator.account_purge.configured_store",
                return_value=store,
            ):
                with self.assertRaises(PurgeError) as caught:
                    purge_member_data(self.member, self.email)
        self.assertIn("projects", caught.exception.remaining)
        self.assertIn("open_webui", caught.exception.remaining)
        self.assert_target_removed()

    def seed_stores(self) -> Store:
        ledger = DailyLedger(self.root / "daily-budget.sqlite")
        ledger.remember_alias(self.email, self.member)
        ledger.remember_alias(self.other_email, self.other)
        with ledger.connection() as db:
            db.executemany(
                "INSERT INTO budget_ledger(kind,period,user,measured_micro) VALUES ('month','2026-12',?,1000000)",
                ((self.member,), (self.other,)),
            )

        create_artifact(
            self.member,
            "target report",
            "target.html",
            b"target",
            "chatcmpl-target",
        )
        create_artifact(
            self.other,
            "other report",
            "other.html",
            b"other",
            "chatcmpl-other",
        )

        image_directory = self.root / "generated-images"
        image_directory.mkdir()
        target_key = "target-upload"
        other_key = "other-upload"
        for key, content in (
            (target_key, b"target image"),
            (other_key, b"other image"),
        ):
            (image_directory / (key + ".png")).write_bytes(content)
            (image_directory / (key + ".json")).write_text("{}")
        (image_directory / (target_key + ".owner")).write_text(
            hashlib.sha256(self.member.encode()).hexdigest()
        )
        (image_directory / (other_key + ".owner")).write_text(
            hashlib.sha256(self.other.encode()).hexdigest()
        )
        (image_directory / "upload-index.json").write_text(
            json.dumps({"target": target_key, "other": other_key})
        )

        with privacy_connection() as db:
            db.executemany(
                "INSERT INTO conversation_privacy VALUES (?,?,?,?,?)",
                (
                    (self.member, "target-chat", "standard", 0, 1),
                    (self.other, "other-chat", "standard", 0, 1),
                ),
            )

        record_owner("chatcmpl-target", self.member)
        record_owner("chatcmpl-other", self.other)

        store = Store(
            self.root / "keys.sqlite", "test-pepper-" * 4, lambda: 1800000000.0
        )
        for member, email, name in (
            (self.member, self.email, "target key"),
            (self.other, self.other_email, "other key"),
        ):
            store.create(
                org_id="fictional-org",
                member_id=member,
                subject=email,
                budget_user=member,
                name=name,
                scopes=["assistant"],
                created_by="operator",
            )

        memory = UserMemory(path=self.root / "user-memory.sqlite")
        memory.write("fictional-org", self.member, MemoryWrite(text="target fact"))
        memory.write("fictional-org", self.other, MemoryWrite(text="other fact"))

        connectors = BrokerStore(self.root / "connectors.sqlite", b"k" * 32)
        connectors.put("fictional-org", "personal", self.member, "target", {})
        connectors.put("fictional-org", "personal", self.other, "other", {})
        return store

    def assert_project_member(self, member: str, email: str) -> None:
        self.assertEqual((member, email), (self.member, self.email))

    def assert_open_webui_email(self, email: str) -> None:
        self.assertEqual(email, self.email)

    def assert_target_removed(self) -> None:
        with sqlite3.connect(self.root / "daily-budget.sqlite") as db:
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM budget_ledger WHERE user=?",
                    (self.member,),
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM budget_alias WHERE bucket=?",
                    (self.member,),
                ).fetchone()[0],
                0,
            )
        with sqlite3.connect(self.root / "artifacts" / "index.sqlite") as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0], 1
            )
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM versions").fetchone()[0], 1
            )
        image_directory = self.root / "generated-images"
        self.assertFalse((image_directory / "target-upload.png").exists())
        self.assertFalse((image_directory / "target-upload.owner").exists())
        self.assertNotIn(
            "target-upload", (image_directory / "upload-index.json").read_text()
        )
        with privacy_connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM conversation_privacy WHERE user=?",
                    (self.member,),
                ).fetchone()[0],
                0,
            )
        with sqlite3.connect(self.root / "request-owners.sqlite") as db:
            owner = hashlib.sha256(self.member.encode()).hexdigest()
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM request_owners WHERE owner=?",
                    (owner,),
                ).fetchone()[0],
                0,
            )
        with sqlite3.connect(self.root / "keys.sqlite") as db:
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM api_keys WHERE member_id=?",
                    (self.member,),
                ).fetchone()[0],
                0,
            )
        with sqlite3.connect(self.root / "user-memory.sqlite") as db:
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM user_memory WHERE subject=?",
                    (self.member,),
                ).fetchone()[0],
                0,
            )
        with sqlite3.connect(self.root / "connectors.sqlite") as db:
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM entries WHERE owner=?",
                    (self.member,),
                ).fetchone()[0],
                0,
            )

    def assert_other_preserved(self) -> None:
        with sqlite3.connect(self.root / "daily-budget.sqlite") as db:
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM budget_ledger WHERE user=?",
                    (self.other,),
                ).fetchone()[0],
                1,
            )
        with sqlite3.connect(self.root / "artifacts" / "index.sqlite") as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0], 1
            )
        self.assertTrue((self.root / "generated-images" / "other-upload.png").exists())
        with privacy_connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM conversation_privacy WHERE user=?",
                    (self.other,),
                ).fetchone()[0],
                1,
            )
        with sqlite3.connect(self.root / "request-owners.sqlite") as db:
            owner = hashlib.sha256(self.other.encode()).hexdigest()
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM request_owners WHERE owner=?",
                    (owner,),
                ).fetchone()[0],
                1,
            )
        with sqlite3.connect(self.root / "keys.sqlite") as db:
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM api_keys WHERE member_id=?",
                    (self.other,),
                ).fetchone()[0],
                1,
            )
        with sqlite3.connect(self.root / "user-memory.sqlite") as db:
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM user_memory WHERE subject=?",
                    (self.other,),
                ).fetchone()[0],
                1,
            )
        with sqlite3.connect(self.root / "connectors.sqlite") as db:
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM entries WHERE owner=?",
                    (self.other,),
                ).fetchone()[0],
                1,
            )


if __name__ == "__main__":
    unittest.main()
