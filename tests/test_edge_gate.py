"""Front-door gate (infra/edge-gate/edge_gate.py): Basic credentials or the signed cookie it
issues let a member in; anything else gets the Basic challenge (2026-12-05, Chrome omits
Basic credentials on the page's own fetch calls)."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import importlib.util
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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


class KratosHandler(BaseHTTPRequestHandler):
    server: KratosServer

    def do_GET(self) -> None:  # noqa: N802 (http.server API)
        self.server.requests.append(
            dict(path=self.path, cookie=self.headers.get("Cookie", ""))
        )
        if self.server.delay:
            time.sleep(self.server.delay)
        body = json.dumps(self.server.response).encode()
        self.send_response(self.server.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        with contextlib.suppress(BrokenPipeError):
            self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        return


class KratosServer(ThreadingHTTPServer):
    response: dict[str, Any]
    status: int
    delay: float
    requests: list[dict[str, str]]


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

    def start_kratos(
        self, response: dict[str, Any], status: int = 200
    ) -> tuple[Any, str]:
        server = KratosServer(("127.0.0.1", 0), KratosHandler)
        server.response = response
        server.status = status
        server.delay = 0.0
        server.requests = []
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server, f"http://127.0.0.1:{server.server_address[1]}"

    @staticmethod
    def kratos_response(
        active: bool,
        verified: bool,
        identity_id: str,
        name: str | None = None,
    ) -> dict[str, Any]:
        traits = {"name": name} if name is not None else {}
        return {
            "active": active,
            "identity": {
                "id": identity_id,
                "traits": traits,
                "verifiable_addresses": [
                    {"address": "fictional-member@example.test", "verified": verified}
                ],
            },
        }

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

    DOWNLOAD = (
        "/api/atlas/orgs/"
        + "0" * 8
        + "-"
        + "0" * 4
        + "-"
        + "0" * 4
        + "-"
        + "0" * 4
        + "-"
        + "0" * 12
        + "/projects/"
        + "1" * 8
        + "-"
        + "1" * 4
        + "-"
        + "1" * 4
        + "-"
        + "1" * 4
        + "-"
        + "1" * 12
        + "/deliverables/"
        + "2" * 8
        + "-"
        + "2" * 4
        + "-"
        + "2" * 4
        + "-"
        + "2" * 4
        + "-"
        + "2" * 12
        + "/download"
    )

    def test_bearer_atl_key_passes_only_on_the_download_route(self) -> None:
        key = "Bearer atl_fictionalkey"
        self.assertEqual(
            self.ask("/check", Authorization=key, **{"X-Original-Uri": self.DOWNLOAD})[
                0
            ],
            200,
        )
        for uri in (
            "/check",
            "/api/atlas/orgs/"
            + "0" * 36
            + "/projects/"
            + "1" * 36
            + "/deliverables/"
            + "2" * 36
            + "/preview",
            self.DOWNLOAD + "/extra",
            self.DOWNLOAD[:-1] + "x",
            "/api/atlas/v1/chat/completions",
        ):
            with self.subTest(uri=uri):
                self.assertEqual(
                    self.ask("/check", Authorization=key, **{"X-Original-Uri": uri})[0],
                    401,
                )
        self.assertEqual(
            self.ask(
                "/check",
                Authorization="Bearer sk-x",
                **{"X-Original-Uri": self.DOWNLOAD},
            )[0],
            401,
        )

    def test_member_cookie_and_basic_still_work_on_the_download_route(self) -> None:
        cookie = self.gate.sign("ada", int(time.time()) + 60)
        self.assertEqual(
            self.ask(
                "/check",
                Cookie=f"atlas_gate={cookie}",
                **{"X-Original-Uri": self.DOWNLOAD},
            )[0],
            200,
        )
        self.assertEqual(
            self.ask(
                "/check",
                Authorization=self.basic("ada", "first-pass"),
                **{"X-Original-Uri": self.DOWNLOAD},
            )[0],
            200,
        )

    def test_an_active_verified_kratos_session_is_accepted_and_cached(self) -> None:
        identity_id = "fictional-identity-7f3a"
        expected = "k-" + hashlib.sha256(identity_id.encode()).hexdigest()[:16]
        kratos, base = self.start_kratos(
            self.kratos_response(True, True, identity_id, "Fictional Member")
        )
        self.gate.kratos_url = base
        logs = io.StringIO()
        with contextlib.redirect_stderr(logs):
            status, headers = self.ask(
                Cookie="ory_kratos_session=fictional-session-value"
            )
            status, headers = self.ask(
                Cookie="ory_kratos_session=fictional-session-value"
            )
        self.assertEqual((status, headers["X-Atlas-Gate-User"]), (200, expected))
        self.assertEqual(headers["X-Atlas-Gate-Name"], "Fictional Member")
        self.assertIsNone(headers["X-Atlas-Gate-Cookie"])
        self.assertEqual(len(kratos.requests), 1)
        self.assertEqual(kratos.requests[0]["path"], "/sessions/whoami")
        self.assertEqual(
            kratos.requests[0]["cookie"], "ory_kratos_session=fictional-session-value"
        )
        self.assertNotIn("fictional-session-value", logs.getvalue())
        self.assertNotIn("fictional-member@example.test", logs.getvalue())

    def test_a_kratos_member_without_a_name_trait_uses_the_verified_address(
        self,
    ) -> None:
        kratos, base = self.start_kratos(
            self.kratos_response(True, True, "fictional-identity-address")
        )
        self.gate.kratos_url = base
        status, headers = self.ask(
            Cookie="ory_kratos_session=fictional-session-address"
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers["X-Atlas-Gate-Name"], "fictional-member@example.test")

    def test_an_unverified_or_inactive_kratos_session_is_refused(self) -> None:
        for response in (
            self.kratos_response(True, False, "fictional-identity-unverified"),
            self.kratos_response(False, True, "fictional-identity-inactive"),
        ):
            with self.subTest(active=response["active"]):
                _, base = self.start_kratos(response)
                self.gate.kratos_url = base
                status, headers = self.ask(
                    Cookie="ory_kratos_session=fictional-session-value"
                )
                self.assertEqual(status, 401)
                self.assertEqual(headers["WWW-Authenticate"], 'Basic realm="Atlas"')

    def test_kratos_failures_are_cached_for_at_most_one_second(self) -> None:
        kratos, base = self.start_kratos(
            self.kratos_response(True, False, "fictional-identity-late")
        )
        self.gate.kratos_url = base
        self.assertEqual(
            self.ask(Cookie="ory_kratos_session=fictional-session-value")[0], 401
        )
        self.assertEqual(
            self.ask(Cookie="ory_kratos_session=fictional-session-value")[0], 401
        )
        self.assertEqual(len(kratos.requests), 1)
        kratos.response = self.kratos_response(True, True, "fictional-identity-late")
        key = hashlib.sha256(b"fictional-session-value").hexdigest()
        self.gate.kratos_verified[key] = (None, None, time.monotonic() - 1.01)
        status, headers = self.ask(Cookie="ory_kratos_session=fictional-session-value")
        expected = "k-" + hashlib.sha256(b"fictional-identity-late").hexdigest()[:16]
        self.assertEqual((status, headers["X-Atlas-Gate-User"]), (200, expected))
        self.assertEqual(len(kratos.requests), 2)

    def test_a_kratos_outage_does_not_lock_out_basic_members(self) -> None:
        original_timeout = edge_gate.KRATOS_TIMEOUT
        edge_gate.KRATOS_TIMEOUT = 0.05
        self.addCleanup(setattr, edge_gate, "KRATOS_TIMEOUT", original_timeout)
        kratos, base = self.start_kratos({})
        kratos.delay = 0.2
        self.gate.kratos_url = base
        status, headers = self.ask(
            Cookie="ory_kratos_session=fictional-session-value",
            Authorization=self.basic("ada", "first-pass"),
        )
        self.assertEqual((status, headers["X-Atlas-Gate-User"]), (200, "ada"))
        self.assertIn("atlas_gate=", headers["X-Atlas-Gate-Cookie"])

    def test_without_the_setting_kratos_cookies_do_not_change_the_gate(self) -> None:
        status, headers = self.ask(
            Cookie="ory_kratos_session=fictional-session-value",
            Authorization=self.basic("ada", "first-pass"),
        )
        self.assertEqual((status, headers["X-Atlas-Gate-User"]), (200, "ada"))
        status, headers = self.ask(Cookie="ory_kratos_session=fictional-session-value")
        self.assertEqual(status, 401)

    def sign_in(self, identifier: str, password: str) -> tuple[int, Any, Any]:
        data = json.dumps({"identifier": identifier, "password": password}).encode()
        request = urllib.request.Request(
            self.base + "/login", data, {"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(request) as reply:
                return reply.status, reply.headers, json.load(reply)
        except urllib.error.HTTPError as error:
            return error.code, error.headers, json.load(error)

    def test_the_sign_in_page_gets_the_member_cookie(self) -> None:
        status, headers, body = self.sign_in("ada@atlas.indidea.org", "first-pass")
        self.assertEqual((status, body), (200, {"ok": True}))
        cookie = headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("Secure", cookie)
        value = cookie.split(";", 1)[0]
        self.assertEqual(self.ask(Cookie=value)[0], 200)
        self.assertEqual(self.sign_in("linus", "second-pass")[0], 200)

    def test_wrong_passwords_are_refused_then_paused(self) -> None:
        for _ in range(edge_gate.FAILURES_ALLOWED):
            status, headers, body = self.sign_in("ada", "wrong")
            self.assertEqual((status, body), (401, {"error": "invalid_credentials"}))
            self.assertIsNone(headers.get("Set-Cookie"))
        # Paused: even the right password waits, and another member is not affected.
        self.assertEqual(self.sign_in("ada", "first-pass")[0], 401)
        self.assertEqual(self.sign_in("linus", "second-pass")[0], 200)
        self.assertEqual(self.sign_in("nobody", "first-pass")[0], 401)

    def test_a_malformed_sign_in_is_refused(self) -> None:
        request = urllib.request.Request(self.base + "/login", b"not json", {})
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request)
        self.assertEqual(caught.exception.code, 400)

    def test_the_atlas_cookie_takes_precedence_over_kratos(self) -> None:
        _, base = self.start_kratos(
            self.kratos_response(True, True, "fictional-identity-other")
        )
        self.gate.kratos_url = base
        atlas_cookie = self.gate.sign("ada", int(time.time()) + 60)
        status, headers = self.ask(
            Cookie=f"ory_kratos_session=fictional-session-value; atlas_gate={atlas_cookie}"
        )
        self.assertEqual((status, headers["X-Atlas-Gate-User"]), (200, "ada"))


if __name__ == "__main__":
    unittest.main()


class BacklogTests(unittest.TestCase):
    def test_the_server_queues_a_page_load_burst(self) -> None:
        # A page load asks the gate about 200 times at once; the default backlog
        # of 5 overflowed and first sign-ins hung (2026-12-06).
        self.assertGreaterEqual(edge_gate.Server.request_queue_size, 512)
        self.assertTrue(edge_gate.Server.daemon_threads)
