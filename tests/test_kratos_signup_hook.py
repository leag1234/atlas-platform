import hashlib
import contextlib
import json
import urllib.request
import threading
import unittest
import tempfile
from http.server import ThreadingHTTPServer
from typing import Any, Iterator
from pathlib import Path
from unittest import mock

import yaml

from infra.kratos.generate_config import main as generate_config
from infra.kratos.generate_config import registration_enabled
from infra.kratos.signup_hook import (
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
        solution = dict(challenge, number=number)
        self.assertTrue(verify_solution(self.settings, solution, now=1000))
        self.assertFalse(verify_solution(self.settings, solution, now=1000))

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
        self.assertEqual(registration_enabled("off"), "false")
        self.assertEqual(registration_enabled("invite"), "true")
        self.assertEqual(registration_enabled("open"), "true")
        with self.assertRaises(ValueError):
            registration_enabled("unexpected")

    def test_registration_hook_is_password_pre_persist_and_interrupts(self) -> None:
        config = self.generated_config("open")
        registration = config["selfservice"]["flows"]["registration"]
        hook = registration["after"]["password"]["hooks"][0]["config"]
        self.assertNotIn("before", registration)
        self.assertTrue(registration["enable_legacy_one_step"])
        self.assertEqual(hook["body"], "file:///etc/config/registration-body.jsonnet")
        self.assertTrue(hook["response"]["parse"])

    def test_registration_is_password_only(self) -> None:
        config = self.generated_config("open")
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

    def generated_config(self, signup_mode: str) -> dict[str, Any]:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "kratos.yml"
            destination = Path(directory) / "generated-kratos.yml"
            source.write_text(
                (Path(__file__).parents[1] / "infra/kratos/kratos.yml").read_text()
            )
            environment = {
                "ATLAS_SIGNUP": signup_mode,
            }
            with mock.patch.dict("os.environ", environment, clear=False):
                with mock.patch(
                    "sys.argv", ["generate_config.py", str(source), str(destination)]
                ):
                    generate_config()
            config = yaml.safe_load(destination.read_text())
            assert isinstance(config, dict)
            return config


if __name__ == "__main__":
    unittest.main()
