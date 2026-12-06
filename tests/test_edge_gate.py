"""Front-door gate (infra/edge-gate/edge_gate.py): Basic credentials or the signed cookie it
issues let a member in; anything else gets the Basic challenge (2026-12-05, Chrome omits
Basic credentials on the page's own fetch calls)."""

from __future__ import annotations

import base64
import importlib.util
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "edge_gate", ROOT / "infra/edge-gate/edge_gate.py"
)
assert spec is not None and spec.loader is not None
edge_gate: Any = importlib.util.module_from_spec(spec)
spec.loader.exec_module(edge_gate)


class Table:
    """Stands for the htpasswd file: fictional members and passwords."""

    def __init__(self, members: dict[str, str]) -> None:
        self.members = members

    def users(self) -> list[str]:
        return list(self.members)

    def check_password(self, member: str, password: str) -> bool:
        return self.members.get(member) == password


class GateTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        secret = Path(folder.name) / "secret"
        secret.write_text("s" * 64)
        self.users = Path(folder.name) / "users"
        self.users.write_text("placeholder\n")
        self.members = {"ada": "first-pass", "linus": "second-pass"}
        self.gate = edge_gate.Gate(
            str(self.users), str(secret), "Atlas", load=lambda _: Table(self.members)
        )
        server = ThreadingHTTPServer(("127.0.0.1", 0), edge_gate.handler(self.gate))
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{server.server_address[1]}"

    def ask(self, path: str = "/check", **headers: str) -> tuple[int, Any]:
        request = urllib.request.Request(self.base + path, headers=headers)
        try:
            with urllib.request.urlopen(request) as reply:
                return reply.status, reply.headers
        except urllib.error.HTTPError as error:
            return error.code, error.headers

    @staticmethod
    def basic(member: str, password: str) -> str:
        return "Basic " + base64.b64encode(f"{member}:{password}".encode()).decode()

    def test_basic_credentials_issue_a_cookie_that_then_suffices(self) -> None:
        status, headers = self.ask(Authorization=self.basic("ada", "first-pass"))
        self.assertEqual((status, headers["X-Atlas-Gate-User"]), (200, "ada"))
        cookie = headers["X-Atlas-Gate-Cookie"].split(";")[0]
        self.assertIn("HttpOnly", headers["X-Atlas-Gate-Cookie"])
        status, headers = self.ask(Cookie="other=1; " + cookie)
        self.assertEqual((status, headers["X-Atlas-Gate-User"]), (200, "ada"))
        self.assertIsNone(headers["X-Atlas-Gate-Cookie"])

    def test_refusals_carry_the_basic_challenge(self) -> None:
        for headers in (
            {},
            {"Authorization": self.basic("ada", "wrong")},
            {"Authorization": self.basic("nobody", "first-pass")},
            {"Authorization": "Bearer sk-anything"},
            {"Cookie": "atlas_gate=forged"},
        ):
            with self.subTest(headers=headers):
                status, reply = self.ask(**headers)
                self.assertEqual(status, 401)
                self.assertEqual(reply["WWW-Authenticate"], 'Basic realm="Atlas"')

    def test_a_tampered_or_expired_cookie_is_refused(self) -> None:
        good = self.gate.sign("ada", int(time.time()) + 60)
        raw = base64.urlsafe_b64decode(good + "=" * (-len(good) % 4))
        forged = (
            base64.urlsafe_b64encode(raw.replace(b"ada", b"eve", 1))
            .decode()
            .rstrip("=")
        )
        for value in (forged, self.gate.sign("ada", int(time.time()) - 1)):
            with self.subTest(value=value[:12]):
                self.assertEqual(self.ask(Cookie=f"atlas_gate={value}")[0], 401)

    def test_removing_a_member_revokes_their_cookie(self) -> None:
        cookie = self.gate.sign("linus", int(time.time()) + 60)
        self.assertEqual(self.ask(Cookie=f"atlas_gate={cookie}")[0], 200)
        del self.members["linus"]
        self.users.write_text("changed\n")
        self.gate.mtime = -2.0  # the file changed: reload
        self.assertEqual(self.ask(Cookie=f"atlas_gate={cookie}")[0], 401)

    def test_the_api_key_path_lets_bearer_requests_through_only_there(self) -> None:
        self.assertEqual(self.ask("/api-key", Authorization="Bearer sk-x")[0], 200)
        self.assertEqual(self.ask("/check", Authorization="Bearer sk-x")[0], 401)


if __name__ == "__main__":
    unittest.main()


class BacklogTests(unittest.TestCase):
    def test_the_server_queues_a_page_load_burst(self) -> None:
        # A page load asks the gate about 200 times at once; the default backlog
        # of 5 overflowed and first sign-ins hung (2026-12-06).
        self.assertGreaterEqual(edge_gate.Server.request_queue_size, 512)
        self.assertTrue(edge_gate.Server.daemon_threads)
