#!/usr/bin/env python3
import argparse
import fcntl
import hashlib
import hmac
import json
import os
import urllib.parse
import secrets
import time
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


class Settings:
    def __init__(self, environ: Mapping[str, str] | None = None) -> None:
        environ = os.environ if environ is None else environ
        self.signup_mode = environ.get("ATLAS_SIGNUP", "off").lower()
        self.hmac_key = environ.get("ATLAS_ALTCHA_HMAC_KEY", "").encode()
        self.challenge_max_number = int(
            environ.get("ATLAS_ALTCHA_MAX_NUMBER", "100000")
        )
        self.challenge_expires_in = int(environ.get("ATLAS_ALTCHA_EXPIRES_IN", "3600"))
        self.challenge_store = Path(
            environ.get("ATLAS_ALTCHA_CHALLENGE_STORE", "altcha-challenges.json")
        )
        self.invitation_hashes = Path(
            environ.get("ATLAS_INVITATION_HASHES", "invitation-hashes.txt")
        )
        self.used_invitation_hashes = Path(
            environ.get("ATLAS_USED_INVITATION_HASHES", "used-invitation-hashes.txt")
        )


def make_challenge(
    settings: Settings, now: int | None = None
) -> tuple[dict[str, Any], int]:
    if not settings.hmac_key:
        raise RuntimeError("ATLAS_ALTCHA_HMAC_KEY must be set")
    now = int(time.time()) if now is None else now
    salt = secrets.token_hex(16)
    number = secrets.randbelow(settings.challenge_max_number + 1)
    salt = f"{salt}?expires={now + settings.challenge_expires_in}&"
    challenge = hashlib.sha256((salt + str(number)).encode()).hexdigest()
    signature = hmac.new(
        settings.hmac_key, challenge.encode(), hashlib.sha256
    ).hexdigest()
    payload = {
        "algorithm": "SHA-256",
        "challenge": challenge,
        "maxnumber": settings.challenge_max_number,
        "salt": salt,
        "signature": signature,
    }
    store_challenge(settings, {**payload, "number": number})
    return payload, number


def store_challenge(settings: Settings, payload: dict[str, Any]) -> None:
    settings.challenge_store.parent.mkdir(parents=True, exist_ok=True)
    with settings.challenge_store.open("a") as store:
        store.write(json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n")


def verify_solution(settings: Settings, solution: Any, now: int | None = None) -> bool:
    if not isinstance(solution, dict):
        return False
    algorithm = solution.get("algorithm")
    challenge = solution.get("challenge")
    signature = solution.get("signature")
    salt = solution.get("salt")
    number = solution.get("number")
    if (
        algorithm != "SHA-256"
        or not isinstance(challenge, str)
        or not isinstance(signature, str)
        or not isinstance(salt, str)
        or type(number) is not int
    ):
        return False
    now = int(time.time()) if now is None else now
    expires = urllib.parse.parse_qs(salt.split("?", 1)[1] if "?" in salt else "").get(
        "expires", [None]
    )[0]
    if expires is None:
        return False
    try:
        expires_at = int(expires)
    except ValueError:
        return False
    if expires_at < now:
        return False
    expected_challenge = hashlib.sha256((salt + str(number)).encode()).hexdigest()
    expected_signature = hmac.new(
        settings.hmac_key, expected_challenge.encode(), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(signature, expected_signature):
        return False
    if not hmac.compare_digest(challenge, expected_challenge):
        return False
    return consume_challenge(settings, solution)


def consume_challenge(settings: Settings, solution: dict[str, Any]) -> bool:
    settings.challenge_store.parent.mkdir(parents=True, exist_ok=True)
    settings.challenge_store.touch(exist_ok=True)
    with settings.challenge_store.open("r+") as store:
        fcntl.lockf(store.fileno(), fcntl.LOCK_EX)
        lines = store.read().splitlines()
        index = next(
            (
                position
                for position, line in enumerate(lines)
                if {
                    key: value
                    for key, value in json.loads(line).items()
                    if key != "maxnumber"
                }
                == solution
            ),
            None,
        )
        if index is None:
            return False
        lines.pop(index)
        store.seek(0)
        store.truncate()
        store.write("".join(f"{line}\n" for line in lines))
        store.flush()
        os.fsync(store.fileno())
    return True


def consume_invitation(settings: Settings, invitation_code: Any) -> bool:
    if not isinstance(invitation_code, str) or not invitation_code:
        return False
    invitation_hash = hashlib.sha256(invitation_code.encode()).hexdigest()
    settings.invitation_hashes.parent.mkdir(parents=True, exist_ok=True)
    settings.used_invitation_hashes.parent.mkdir(parents=True, exist_ok=True)
    settings.used_invitation_hashes.touch(exist_ok=True)
    with settings.invitation_hashes.open("a+") as available_file:
        fcntl.flock(available_file.fileno(), fcntl.LOCK_EX)
        available_file.seek(0)
        available_hashes = {
            line.strip() for line in available_file.read().splitlines() if line.strip()
        }
        if invitation_hash not in available_hashes:
            return False
        with settings.used_invitation_hashes.open("r+") as used_file:
            used_hashes = {
                line.strip() for line in used_file.read().splitlines() if line.strip()
            }
            if invitation_hash in used_hashes:
                return False
            available_file.seek(0)
            available_file.truncate()
            available_file.write(
                "".join(
                    f"{line}\n" for line in sorted(available_hashes - {invitation_hash})
                )
            )
            used_file.seek(0, 0)
            used_file.write(
                "".join(f"{line}\n" for line in sorted(used_hashes | {invitation_hash}))
            )
            used_file.truncate()
            available_file.flush()
            os.fsync(available_file.fileno())
            used_file.flush()
            os.fsync(used_file.fileno())
        return True


class SignupHookHandler(BaseHTTPRequestHandler):
    def __init__(self, *args: Any, settings: Settings, **kwargs: Any) -> None:
        self.settings = settings
        super().__init__(*args, **kwargs)

    def do_GET(self) -> None:
        if self.path != "/challenge":
            self.send_json(404, {"error": "not_found"})
            return
        try:
            payload, _ = make_challenge(self.settings)
        except RuntimeError as error:
            self.send_json(500, {"error": str(error)})
            return
        self.send_json(200, payload)

    def do_POST(self) -> None:
        if self.path != "/registration":
            self.send_json(404, {"error": "not_found"})
            return
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
            request = json.loads(self.rfile.read(content_length))
        except (ValueError, json.JSONDecodeError):
            self.send_json(400, {"error": "invalid_json"})
            return
        transient_payload = request.get("transient_payload", {})
        if not isinstance(transient_payload, dict):
            transient_payload = {}
        if not verify_solution(self.settings, transient_payload.get("altcha")):
            self.send_json(
                409,
                interrupt_response(
                    4000001, "The anti-bot check could not be verified."
                ),
            )
            return
        if self.settings.signup_mode == "invite" and not consume_invitation(
            self.settings, transient_payload.get("invitation_code")
        ):
            self.send_json(
                409,
                interrupt_response(4000002, "This invitation code is not available."),
            )
            return
        self.send_json(200, {})

    def send_json(self, status: int, body: dict[str, Any]) -> None:
        encoded = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format: str, *args: Any) -> None:
        return


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    settings = Settings()
    server = ThreadingHTTPServer(
        (args.host, args.port),
        lambda *handler_args, **kwargs: SignupHookHandler(
            *handler_args, settings=settings, **kwargs
        ),
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def interrupt_response(message_id: int, text: str) -> dict[str, Any]:
    return {
        "messages": [
            {
                "instance_ptr": "",
                "messages": [
                    {
                        "id": message_id,
                        "text": text,
                        "type": "error",
                    }
                ],
            }
        ]
    }


if __name__ == "__main__":
    main()
