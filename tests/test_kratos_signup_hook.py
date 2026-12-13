import hashlib
import contextlib
import json
import urllib.request
import threading
import unittest
import tempfile
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from typing import Any, Iterator
from pathlib import Path
from urllib.error import HTTPError

import yaml

from infra.kratos.signup_hook import (
    DeleteRefused,
    Settings,
    SignupHookHandler,
    consume_invitation,
    interrupt_response,
    make_challenge,
    verify_solution,
)


class SignupHookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        root = Path(self.temporary_directory.name)
        self.available = root / "invitation-hashes.txt"
        self.used = root / "used-invitation-hashes.txt"
        self.invitation_hash = hashlib.sha256(b"valid-code").hexdigest()
        self.available.write_text(self.invitation_hash + "\n")
        self.settings = Settings(
            {
                "ATLAS_SIGNUP": "invite",
                "ATLAS_ALTCHA_HMAC_KEY": "test-hmac-key",
                "ATLAS_ALTCHA_CHALLENGE_STORE": str(root / "altcha-challenges.json"),
                "ATLAS_INVITATION_HASHES": str(self.available),
                "ATLAS_USED_INVITATION_HASHES": str(self.used),
            }
        )

    def test_valid_solution_is_accepted_and_replay_is_rejected(self) -> None:
        challenge, number = make_challenge(self.settings, now=1000)
        solution = {
            key: value
            for key, value in dict(challenge, number=number).items()
            if key != "maxnumber"
        }
        self.assertTrue(verify_solution(self.settings, solution, now=1000))
        self.assertFalse(verify_solution(self.settings, solution, now=1000))

    def test_solution_field_order_does_not_affect_replay_check(self) -> None:
        challenge, number = make_challenge(self.settings, now=1000)
        solution = dict(challenge, number=number)
        reordered = {
            "number": solution["number"],
            "signature": solution["signature"],
            "salt": solution["salt"],
            "challenge": solution["challenge"],
            "algorithm": solution["algorithm"],
        }
        self.assertTrue(verify_solution(self.settings, reordered, now=1000))

    def test_solution_without_maxnumber_is_accepted(self) -> None:
        challenge, number = make_challenge(self.settings, now=1000)
        solution = {
            key: value
            for key, value in dict(challenge, number=number).items()
            if key != "maxnumber"
        }
        self.assertTrue(verify_solution(self.settings, solution, now=1000))

    def test_invalid_solution_is_rejected(self) -> None:
        challenge, number = make_challenge(self.settings, now=1000)
        invalid = dict(challenge, number=number + 1)
        self.assertFalse(verify_solution(self.settings, invalid, now=1000))

    def test_invalid_signature_does_not_consume_challenge(self) -> None:
        challenge, number = make_challenge(self.settings, now=1000)
        invalid = dict(challenge, number=number, signature="0" * 64)
        self.assertFalse(verify_solution(self.settings, invalid, now=1000))
        stored = self.settings.challenge_store.read_text().splitlines()
        self.assertEqual(len(stored), 1)
        self.assertIn(json.loads(stored[0])["challenge"], challenge["challenge"])

    def test_invite_modes(self) -> None:
        self.assertFalse(consume_invitation(self.settings, None))
        self.assertFalse(consume_invitation(self.settings, "unknown-code"))
        self.assertTrue(consume_invitation(self.settings, "valid-code"))
        self.assertFalse(consume_invitation(self.settings, "valid-code"))
        self.assertEqual(self.available.read_text(), "")
        self.assertEqual(self.used.read_text(), self.invitation_hash + "\n")

    def test_concurrent_invitation_use_is_single_use(self) -> None:
        racing_hash = hashlib.sha256(b"racing-code").hexdigest()
        self.available.write_text(racing_hash + "\n")
        results = []
        barrier = threading.Barrier(8)

        def consume() -> None:
            barrier.wait()
            results.append(consume_invitation(self.settings, "racing-code"))

        threads = [threading.Thread(target=consume) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(results.count(True), 1)
        self.assertEqual(results.count(False), 7)

    def test_off_mode_disables_registration(self) -> None:
        compose = yaml.safe_load(
            (Path(__file__).parents[1] / "infra/kratos/compose.example.yml").read_text()
        )
        kratos = compose["services"]["kratos"]
        self.assertEqual(
            kratos["environment"]["SELFSERVICE_FLOWS_REGISTRATION_ENABLED"],
            "${ATLAS_SIGNUP_REGISTRATION_ENABLED:?set ATLAS_SIGNUP_REGISTRATION_ENABLED}",
        )
        self.assertNotIn("python", yaml.dump(kratos))

    def test_registration_hook_is_password_pre_persist_and_interrupts(self) -> None:
        config = self.static_config()
        registration = config["selfservice"]["flows"]["registration"]
        hooks = registration["after"]["password"]["hooks"]
        hook = hooks[0]["config"]
        self.assertNotIn("before", registration)
        self.assertTrue(registration["enable_legacy_one_step"])
        self.assertEqual(hook["body"], "file:///etc/config/registration-body.jsonnet")
        self.assertTrue(hook["response"]["parse"])
        self.assertEqual([item["hook"] for item in hooks], ["web_hook", "session"])

    def test_registration_is_password_only(self) -> None:
        config = self.static_config()
        methods = config["selfservice"]["methods"]
        self.assertNotIn("methods", config)
        self.assertTrue(methods["password"]["enabled"])
        self.assertTrue(methods["code"]["enabled"])
        self.assertFalse(methods["code"]["passwordless_enabled"])
        self.assertFalse(methods["code"]["mfa_enabled"])
        self.assertTrue(
            config["selfservice"]["flows"]["registration"]["enable_legacy_one_step"]
        )

    def test_identity_schema_has_only_email_trait(self) -> None:
        schema = json.loads(
            (
                Path(__file__).parents[1] / "infra/kratos/identity.schema.json"
            ).read_text()
        )
        traits = schema["properties"]["traits"]
        self.assertEqual(list(traits["properties"]), ["email"])
        self.assertEqual(traits["required"], ["email"])
        self.assertFalse(traits["additionalProperties"])
        self.assertTrue(
            traits["properties"]["email"]["ory.sh/kratos"]["credentials"]["password"][
                "identifier"
            ]
        )

    def test_interrupt_response_matches_kratos_web_hook_parser(self) -> None:
        response = interrupt_response(
            4000001, "The anti-bot check could not be verified."
        )
        self.assertEqual(
            response,
            {
                "messages": [
                    {
                        "instance_ptr": "",
                        "messages": [
                            {
                                "id": 4000001,
                                "text": "The anti-bot check could not be verified.",
                                "type": "error",
                            }
                        ],
                    }
                ]
            },
        )

    def test_challenge_http_endpoint_returns_payload(self) -> None:
        with self.launch_hook() as port:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/challenge"
            ) as response:
                payload = json.load(response)
        self.assertEqual(payload["algorithm"], "SHA-256")
        self.assertIn("challenge", payload)
        self.assertIn("signature", payload)

    def test_delete_accepts_fresh_verified_session(self) -> None:
        calls: list[tuple[str, str]] = []
        session = self.verified_session()
        with self.launch_delete_hook(
            session,
            purge=lambda member, email: calls.append(("purge", f"{member}:{email}")),
            delete_identity=lambda identity_id: calls.append(("identity", identity_id)),
        ) as port:
            request = urllib.request.Request(
                f"http://127.0.0.1:{port}/delete",
                data=b"{}",
                headers={
                    "Content-Type": "application/json",
                    "Cookie": "kratos_session=fictional",
                },
                method="POST",
            )
            with urllib.request.urlopen(request) as response:
                self.assertEqual(response.status, 204)
        self.assertEqual(
            calls,
            [
                ("purge", "k-ea15a79c0187bb58:fictional@example.invalid"),
                ("identity", "fictional-id"),
            ],
        )

    def test_delete_refuses_session_outside_freshness_window(self) -> None:
        calls: list[str] = []
        session = self.verified_session(
            authenticated_at=datetime.now(timezone.utc) - timedelta(seconds=901)
        )
        with self.launch_delete_hook(
            session,
            purge=lambda *args: calls.append("purge"),
            delete_identity=lambda *args: calls.append("identity"),
        ) as port:
            request = urllib.request.Request(
                f"http://127.0.0.1:{port}/delete",
                data=b"{}",
                headers={
                    "Content-Type": "application/json",
                    "Cookie": "kratos_session=fictional",
                },
                method="POST",
            )
            with self.assertRaises(HTTPError) as caught:
                urllib.request.urlopen(request)
        self.assertEqual(caught.exception.code, 401)
        self.assertEqual(
            json.loads(caught.exception.read()), {"error": "stale_session"}
        )
        self.assertEqual(calls, [])

    def test_delete_keeps_identity_when_data_purge_fails(self) -> None:
        calls: list[str] = []

        def purge(member: str, email: str) -> None:
            calls.append("purge")
            raise DeleteRefused(503, "purge_incomplete")

        with self.launch_delete_hook(
            self.verified_session(),
            purge=purge,
            delete_identity=lambda *args: calls.append("identity"),
        ) as port:
            request = urllib.request.Request(
                f"http://127.0.0.1:{port}/delete",
                data=b"{}",
                headers={
                    "Content-Type": "application/json",
                    "Cookie": "kratos_session=fictional",
                },
                method="POST",
            )
            with self.assertRaises(HTTPError) as caught:
                urllib.request.urlopen(request)
        self.assertEqual(caught.exception.code, 503)
        self.assertEqual(
            json.loads(caught.exception.read()), {"error": "purge_incomplete"}
        )
        self.assertEqual(calls, ["purge"])

    def verified_session(
        self, authenticated_at: datetime | None = None
    ) -> dict[str, Any]:
        return {
            "active": True,
            "authenticated_at": (
                authenticated_at or datetime.now(timezone.utc) - timedelta(seconds=60)
            ).isoformat(),
            "identity": {
                "id": "fictional-id",
                "verifiable_addresses": [
                    {"value": "fictional@example.invalid", "verified": True}
                ],
            },
        }

    @contextlib.contextmanager
    def launch_delete_hook(
        self,
        session: dict[str, Any],
        *,
        purge: Any,
        delete_identity: Any,
    ) -> Iterator[int]:
        settings = Settings(
            {
                "ATLAS_ACCOUNT_DELETION_ENABLED": "1",
                "ATLAS_ACCOUNT_DELETE_FRESHNESS_SECONDS": "900",
                "ATLAS_PURGE_URL": "http://127.0.0.1",
                "ATLAS_PURGE_TOKEN": "fictional-token",
            }
        )

        class Handler(SignupHookHandler):
            def kratos_session(self) -> dict[str, Any]:
                return dict(session)

            def purge_member(self, member: str, email: str) -> None:
                purge(member, email)

            def delete_identity(self, identity_id: str) -> None:
                delete_identity(identity_id)

        server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            lambda *args, **kwargs: Handler(*args, settings=settings, **kwargs),
        )
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield port
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    @contextlib.contextmanager
    def launch_hook(self) -> Iterator[int]:
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            lambda *args, **kwargs: SignupHookHandler(
                *args, settings=self.settings, **kwargs
            ),
        )
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield port
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def static_config(self) -> dict[str, Any]:
        config = yaml.safe_load(
            (Path(__file__).parents[1] / "infra/kratos/kratos.yml").read_text()
        )
        assert isinstance(config, dict)
        return config


if __name__ == "__main__":
    unittest.main()
