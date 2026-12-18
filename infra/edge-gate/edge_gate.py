#!/usr/bin/env python3
"""edge_gate.py: nginx auth_request gate for an Atlas instance's front door (2026-12-05).

Why: Chrome sends the HTTP Basic credentials with page navigations but not with every
fetch() the page makes; the interface's own calls (/api/config, the sign-in) got 401 and
a Chrome member never got in (Firefox sends them every time, so it went unnoticed).

What: nginx asks this gate for every protected request (auth_request). The gate allows
  - a valid "atlas_gate" cookie: member name, expiry and an HMAC-SHA256 under a secret
    file; the member must still be in the htpasswd file (removing them revokes it);
  - HTTP Basic credentials checked against the same htpasswd file (bcrypt or apr1); on
    success it returns a fresh cookie for nginx to set (X-Atlas-Gate-Cookie);
   - on the API-key path only (/api-key variant): any "Bearer" request, unchanged
     behaviour (the key edge behind nginx checks the key);
   - on the deliverable download route only (nginx passes the original URI to
     /check): a "Bearer atl_" key, so an API key can download its deliverables
     through the front door; ownership stays with the orchestrator.
Otherwise 401 with WWW-Authenticate Basic, so browsers still show their password prompt.
  The member identifier goes back to nginx in X-Atlas-Gate-User; Kratos members also
  receive a display name in X-Atlas-Gate-Name. Never logs a credential.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
import urllib.error
import urllib.request

COOKIE = "atlas_gate"
KRATOS_COOKIE = "ory_kratos_session"
# The one front-door route an API key may use: nginx passes the original URI to
# /check, so the gate can match it exactly. The orchestrator still checks ownership.
DOWNLOAD_PATH = re.compile(
    r"^/api/atlas/orgs/[0-9a-f-]{36}/projects/[0-9a-f-]{36}"
    r"/deliverables/[0-9a-f-]{36}/download$"
)
LIFETIME = 14 * 24 * 3600
CACHE_SECONDS = 600
KRATOS_CACHE_SECONDS = 5
KRATOS_FAILURE_SECONDS = 1
KRATOS_CACHE_SIZE = 1024
KRATOS_TIMEOUT = 2
# Sign-in from the page (POST /login): a body this size at most, and after FAILURES_ALLOWED
# wrong passwords for one name, FAILURE_PAUSE seconds before the next try is even checked.
LOGIN_BODY_BYTES = 4096
FAILURES_ALLOWED = 5
FAILURE_PAUSE = 60


def htpasswd_table(path: str) -> Any:
    """The htpasswd file (bcrypt and apr1), read with passlib on the host."""
    from passlib.apache import HtpasswdFile

    return HtpasswdFile(path)


class Gate:
    def __init__(
        self,
        htpasswd: str,
        secret_file: str,
        realm: str,
        load: Callable[[str], Any] = htpasswd_table,
        kratos_url: str | None = None,
    ) -> None:
        self.path, self.realm, self.load = htpasswd, realm, load
        self.kratos_url = kratos_url.rstrip("/") if kratos_url else None
        with open(secret_file, "rb") as handle:
            self.secret = handle.read().strip()
        if len(self.secret) < 32:
            raise SystemExit("secret too short")
        self.lock = threading.Lock()
        self.mtime = -1.0
        self.users: Any = None
        # sha256(Authorization header) -> (member, verified_at): bcrypt once per 10 min.
        self.verified: dict[str, tuple[str, float]] = {}
        # sha256(session cookie) -> (member, display name, verified_at): whoami once per 5 s.
        self.kratos_verified: dict[str, tuple[str | None, str | None, float]] = {}
        # name -> (wrong passwords in a row, time of the last one), for the sign-in page.
        self.failures: dict[str, tuple[int, float]] = {}
        self.email_domain = os.environ.get(
            "ATLAS_GATE_EMAIL_DOMAIN", "atlas.indidea.org"
        )

    def table(self) -> Any:
        mtime = os.stat(self.path).st_mtime
        with self.lock:
            if self.users is None or mtime != self.mtime:
                self.users, self.mtime = self.load(self.path), mtime
                self.verified.clear()
            return self.users

    def sign(self, member: str, expires: int) -> str:
        body = f"{member}|{expires}"
        mac = hmac.new(self.secret, body.encode(), hashlib.sha256).digest()
        return base64.urlsafe_b64encode(body.encode() + b"|" + mac).decode().rstrip("=")

    def cookie_member(self, header: str) -> str | None:
        for part in header.split(";"):
            name, _, value = part.strip().partition("=")
            if name != COOKIE or not value:
                continue
            try:
                raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
                member, expires, mac = raw.split(b"|", 2)
                body = member + b"|" + expires
                good = hmac.new(self.secret, body, hashlib.sha256).digest()
                if hmac.compare_digest(mac, good) and int(expires) > time.time():
                    name_ = member.decode()
                    if name_ in self.table().users():
                        return name_
            except (ValueError, UnicodeDecodeError):
                return None
        return None

    def password_member(self, identifier: str, password: str) -> str | None:
        """The member a name and password from the sign-in page belong to, or None.

        The name may be written as the interface shows it (name@domain). Repeated wrong
        passwords for one name are paused, so the page cannot be used to guess them.
        """
        name = identifier.strip()
        suffix = "@" + self.email_domain
        if name.lower().endswith(suffix.lower()):
            name = name[: -len(suffix)]
        if not name or len(name) > 200 or not password or len(password) > 1024:
            return None
        now = time.time()
        with self.lock:
            count, last = self.failures.get(name, (0, 0.0))
            if count >= FAILURES_ALLOWED and now - last < FAILURE_PAUSE:
                return None
        table = self.table()
        if name in table.users() and table.check_password(name, password):
            with self.lock:
                self.failures.pop(name, None)
            return name
        with self.lock:
            if len(self.failures) > 10000:
                self.failures.clear()
            self.failures[name] = (count + 1, now)
        return None

    def basic_member(self, header: str) -> str | None:
        if not header.lower().startswith("basic "):
            return None
        key = hashlib.sha256(header.encode()).hexdigest()
        table = self.table()
        with self.lock:
            hit = self.verified.get(key)
        if hit and time.time() - hit[1] < CACHE_SECONDS:
            return hit[0]
        try:
            member, _, password = (
                base64.b64decode(header[6:].strip()).decode().partition(":")
            )
        except (ValueError, UnicodeDecodeError):
            return None
        if not member or not table.check_password(member, password):
            return None
        with self.lock:
            self.verified[key] = (member, time.time())
        return member

    def kratos_member(self, cookie_header: str) -> tuple[str | None, str | None]:
        if not self.kratos_url:
            return None, None
        session = ""
        for part in cookie_header.split(";"):
            name, _, value = part.strip().partition("=")
            if name == KRATOS_COOKIE and value:
                session = value
                break
        if not session:
            return None, None
        key = hashlib.sha256(session.encode()).hexdigest()
        now = time.monotonic()
        with self.lock:
            hit = self.kratos_verified.get(key)
        if hit:
            age = now - hit[2]
            if age < (KRATOS_CACHE_SECONDS if hit[0] else KRATOS_FAILURE_SECONDS):
                return hit[0], hit[1]
        request = urllib.request.Request(
            self.kratos_url + "/sessions/whoami",
            headers={"Cookie": f"{KRATOS_COOKIE}={session}"},
        )
        try:
            with urllib.request.urlopen(request, timeout=KRATOS_TIMEOUT) as reply:
                if reply.status != 200:
                    self.cache_kratos_failure(key)
                    return None, None
                payload = json.loads(reply.read().decode())
        except (OSError, UnicodeDecodeError, ValueError, urllib.error.URLError):
            self.cache_kratos_failure(key)
            return None, None
        if not isinstance(payload, dict) or payload.get("active") is not True:
            self.cache_kratos_failure(key)
            return None, None
        identity = payload.get("identity")
        if not isinstance(identity, dict):
            self.cache_kratos_failure(key)
            return None, None
        identity_id = identity.get("id")
        if not isinstance(identity_id, str) or not identity_id:
            self.cache_kratos_failure(key)
            return None, None
        addresses = identity.get("verifiable_addresses")
        if not isinstance(addresses, list):
            self.cache_kratos_failure(key)
            return None, None
        if not any(
            isinstance(address, dict) and address.get("verified") is True
            for address in addresses
        ):
            self.cache_kratos_failure(key)
            return None, None
        member = "k-" + hashlib.sha256(identity_id.encode()).hexdigest()[:16]
        traits = identity.get("traits")
        display_name = None
        if isinstance(traits, dict):
            name_trait = traits.get("name")
            if isinstance(name_trait, str) and name_trait.strip():
                display_name = name_trait.strip()
        if display_name is None:
            display_name = next(
                (
                    address.get("address")
                    for address in addresses
                    if isinstance(address, dict)
                    and address.get("verified") is True
                    and isinstance(address.get("address"), str)
                    and address["address"].strip()
                ),
                None,
            )
        with self.lock:
            if len(self.kratos_verified) >= KRATOS_CACHE_SIZE:
                oldest = min(
                    self.kratos_verified, key=lambda item: self.kratos_verified[item][1]
                )
                del self.kratos_verified[oldest]
            self.kratos_verified[key] = (member, display_name, time.monotonic())
        return member, display_name

    def cache_kratos_failure(self, key: str) -> None:
        with self.lock:
            if len(self.kratos_verified) >= KRATOS_CACHE_SIZE:
                oldest = min(
                    self.kratos_verified, key=lambda item: self.kratos_verified[item][1]
                )
                del self.kratos_verified[oldest]
            self.kratos_verified[key] = (None, None, time.monotonic())


def handler(gate: Gate) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 (http.server API)
            authorization = self.headers.get("Authorization", "")
            if self.path == "/api-key" and authorization.lower().startswith("bearer "):
                return self.answer(200, "")
            if (
                self.path == "/check"
                and DOWNLOAD_PATH.match(self.headers.get("X-Original-Uri", self.path))
                and authorization.startswith("Bearer atl_")
            ):
                return self.answer(200, "")
            member = gate.cookie_member(self.headers.get("Cookie", ""))
            fresh = None
            display_name = None
            if member is None:
                member, display_name = gate.kratos_member(
                    self.headers.get("Cookie", "")
                )
            if member is None:
                member = gate.basic_member(authorization)
                if member is not None:
                    fresh = gate.sign(member, int(time.time()) + LIFETIME)
            if member is None:
                return self.answer(401, "")
            return self.answer(200, member, fresh, display_name)

        def do_POST(self) -> None:  # noqa: N802 (http.server API)
            # The sign-in page (/account/gate/sign-in through nginx): the same members as
            # Basic, in a form of Atlas instead of the browser's own password box.
            if self.path != "/login":
                return self.reply(404, {"error": "not_found"})
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > LOGIN_BODY_BYTES:
                return self.reply(400, {"error": "invalid_request"})
            try:
                body = json.loads(self.rfile.read(length))
                identifier, password = str(body["identifier"]), str(body["password"])
            except (ValueError, KeyError, TypeError):
                return self.reply(400, {"error": "invalid_request"})
            member = gate.password_member(identifier, password)
            if member is None:
                return self.reply(401, {"error": "invalid_credentials"})
            cookie = gate.sign(member, int(time.time()) + LIFETIME)
            return self.reply(
                200,
                {"ok": True},
                f"{COOKIE}={cookie}; Path=/; Max-Age={LIFETIME}; HttpOnly; Secure; SameSite=Lax",
            )

        def reply(
            self, status: int, value: dict[str, Any], cookie: str | None = None
        ) -> None:
            data = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def answer(
            self,
            status: int,
            member: str,
            cookie: str | None = None,
            display_name: str | None = None,
        ) -> None:
            self.send_response(status)
            if status == 401:
                self.send_header("WWW-Authenticate", f'Basic realm="{gate.realm}"')
            if member:
                self.send_header("X-Atlas-Gate-User", member)
            if display_name:
                self.send_header("X-Atlas-Gate-Name", display_name)
            if cookie:
                self.send_header(
                    "X-Atlas-Gate-Cookie",
                    f"{COOKIE}={cookie}; Path=/; Max-Age={LIFETIME}; HttpOnly; Secure; SameSite=Lax",
                )
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args: object) -> None:  # no request log (cookies, users)
            return

    return Handler


class Server(ThreadingHTTPServer):
    # nginx asks the gate for every protected request: a page load sends about 200
    # at once. The default backlog of 5 overflowed (13,526 drops on 2026-12-06) and the
    # kernel retried connections after 1, 3, 7... s, so first sign-ins hung or never came.
    request_queue_size = 1024
    daemon_threads = True


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--htpasswd", required=True)
    parser.add_argument("--secret-file", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--realm", default="Atlas")
    parser.add_argument(
        "--kratos-url",
        default=os.environ.get("ATLAS_GATE_KRATOS_URL"),
        help="optional Kratos public URL, for example http://127.0.0.1:4433",
    )
    args = parser.parse_args()
    gate = Gate(args.htpasswd, args.secret_file, args.realm, kratos_url=args.kratos_url)
    gate.table()
    Server(("127.0.0.1", args.port), handler(gate)).serve_forever()


if __name__ == "__main__":
    main()
