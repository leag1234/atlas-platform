import hashlib
import threading
import unittest
import tempfile
from pathlib import Path

from infra.kratos.generate_config import registration_enabled
from infra.kratos.signup_hook import (
    Settings,
    consume_invitation,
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


if __name__ == "__main__":
    unittest.main()
