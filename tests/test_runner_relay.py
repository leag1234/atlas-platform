"""Connected computers: relay gate, signed announcements, tokens, guard, dialogue.

Credential-free. Keys are generated in temporary directories with the system's
ssh-keygen; nothing reaches a network.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from typing import Any
import unittest
from unittest.mock import patch

from services.orchestrator import machine_connect
from services.orchestrator import work_machine_tools as machines
from services.orchestrator.work_remote_tools import written_snapshot
from services.runner import relay, remote_process
from services.runner.broker import Broker
from services.runner.machines import Enrolment, valid_project_dir
from services.runner.policy import RunnerError, decision

ROOT = Path(__file__).resolve().parents[1]
MACHINE = "4f6c2a0e-1b2d-4c3e-8f9a-0123456789ab"
FOLDER = "/home/ada/code/orbit"


def keypair(folder: str) -> tuple[Path, str]:
    path = Path(folder) / "host"
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)],
        check=True,
        capture_output=True,
    )
    return path, path.with_suffix(".pub").read_text().strip()


def sign(key: Path, text: str) -> str:
    return subprocess.run(
        ["ssh-keygen", "-Y", "sign", "-f", str(key), "-n", "atlas-connect"],
        input=text,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


class GuardTests(unittest.TestCase):
    def outcome(self, command: str, mode: str = "auto") -> str:
        return decision(command, mode, [], [], [], [], FOLDER)

    def test_ordinary_project_work_runs_without_asking(self) -> None:
        for command in (
            "make test",
            "python3 -m pytest -q",
            "npm run build",
            "git status",
            "git add -A",
            "git commit -m 'Add parser'",
            "git pull --ff-only",
            "mkdir -p build/out",
            "cp src/a.py build/a.py",
            "ssh buildbox uname -a",
            "ssh -o BatchMode=yes buildbox make -C /srv/app test",
            "gh pr view 12",
            "cat README.md",
            "ls ../orbit/src",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.outcome(command), "auto_mode")

    def test_risky_commands_wait_for_the_user(self) -> None:
        for command in (
            "rm -rf build",
            "sudo apt-get install foo",
            "git push origin main",
            "git -C . push",
            "git reset --hard HEAD~1",
            "git clean -fdx",
            "git branch -D old",
            "git checkout -- .",
            "npm publish",
            "docker push registry.example/app",
            "cp build/app /usr/local/bin/app",
            "mv notes.txt ~/notes.txt",
            "touch ../other-project/x",
            "python3 -c 'print(1)'",
            "node -e 'process.exit(0)'",
            "ssh buildbox rm -rf /srv/app",
            "ssh buildbox",
            "ssh buildbox touch /srv/app/x",
            "scp dist/app.tgz buildbox:/srv",
            "find . -name '*.o' -delete",
            "sed -i s/a/b/ ../elsewhere.txt",
            "gh pr merge 12",
            "curl -X POST https://example.org/hook",
            "launchctl unload x",
            "kill 4242",
            "make test && git push",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.outcome(command), "awaiting_approval")

    def test_guard_only_applies_to_connected_computers_and_rules_still_win(
        self,
    ) -> None:
        self.assertEqual(decision("rm -rf build", "auto", [], [], [], []), "auto_mode")
        self.assertEqual(
            decision(
                "git push origin main",
                "auto",
                [],
                [],
                [],
                ["git push upstream *"],
                FOLDER,
            ),
            "awaiting_approval",
        )
        self.assertEqual(
            decision(
                "git push origin main", "auto", [], [], [], ["git push *"], FOLDER
            ),
            "auto_rule",
        )
        self.assertEqual(
            decision("rm -rf build", "auto", [], ["rm *"], [], [], FOLDER), "denied"
        )
        self.assertEqual(self.outcome("make test", "ask"), "awaiting_approval")


class GateTests(unittest.TestCase):
    def test_gate_lists_one_line_per_computer_and_forgets_it(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            _, first = keypair(folder)
            other = "4f6c2a0e-1b2d-4c3e-8f9a-0123456789ac"
            with patch.dict(os.environ, {"ATLAS_RELAY_GATE": folder + "/gate/hosts"}):
                relay.admit(MACHINE, first)
                relay.admit(other, first + " comment")
                relay.admit(MACHINE, first)
                lines = Path(folder, "gate/hosts").read_text().splitlines()
                self.assertEqual(len(lines), 2)
                self.assertTrue(all(line.startswith("ssh-ed25519 ") for line in lines))
                self.assertTrue(relay.revoke(MACHINE))
                self.assertFalse(relay.revoke(MACHINE))
                self.assertEqual(
                    Path(folder, "gate/hosts").read_text().splitlines(),
                    [" ".join(first.split()[:2]) + " atlas-" + other],
                )
                for bad in ("ssh-rsa AAAA", "ssh-ed25519 AAAA\nssh-ed25519 B", ""):
                    with self.assertRaises(RunnerError):
                        relay.admit(MACHINE, bad)
                with self.assertRaises(RunnerError):
                    relay.admit("../x", first)


class AnnouncementTests(unittest.TestCase):
    def test_only_the_enrolled_key_announces_a_fresh_session(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            key, public = keypair(folder)
            now = int(time.time())
            text = relay.message(MACHINE, "dfQO2yU7r1nqhbS4LCva:Wzo6XToyMjIy", now)
            found = relay.verify(public, text, sign(key, text))
            self.assertEqual(
                found,
                dict(
                    target_id=MACHINE, user="dfQO2yU7r1nqhbS4LCva:Wzo6XToyMjIy", at=now
                ),
            )
            ended = relay.message(MACHINE, None, now + 1)
            self.assertIsNone(relay.verify(public, ended, sign(key, ended))["user"])
            with self.assertRaises(RunnerError):
                relay.verify(public, text.replace("dfQO", "dfQP"), sign(key, text))
            old = relay.message(MACHINE, "dfQO2yU7r1nqhbS4LCva", now - 3600)
            with self.assertRaises(RunnerError):
                relay.verify(public, old, sign(key, old))
            hostile = relay.message(MACHINE, "-oProxyCommand=id", now)
            with self.assertRaises(RunnerError):
                relay.verify(public, hostile, sign(key, hostile))
        with tempfile.TemporaryDirectory() as other:
            other_key, _ = keypair(other)
            with self.assertRaises(RunnerError):
                relay.verify(public, text, sign(other_key, text))


class TokenTests(unittest.TestCase):
    def setUp(self) -> None:
        environment = patch.dict(
            os.environ,
            {
                "ATLAS_PROJECT_IDENTITY_SECRET": "s" * 40,
                "ATLAS_RELAY_CONNECT_ORIGIN": "https://atlas.example.org",
            },
        )
        environment.start()
        self.addCleanup(environment.stop)

    def test_token_binds_member_machine_and_expiry(self) -> None:
        org = "0d7d8e0e-0000-4000-8000-000000000001"
        token = machine_connect.enrolment_token(
            "ada@example.org", org, MACHINE, "n" * 43
        )
        claims = machine_connect.unseal(token, "enrol")
        self.assertEqual(
            (claims["s"], claims["o"], claims["m"]), ("ada@example.org", org, MACHINE)
        )
        with self.assertRaises(ValueError):
            machine_connect.unseal(token, "machine")
        body, mac = token.split(".")
        forged = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        forged["m"] = "4f6c2a0e-1b2d-4c3e-8f9a-0123456789ac"
        tampered = (
            base64.urlsafe_b64encode(json.dumps(forged).encode()).decode().rstrip("=")
        )
        with self.assertRaises(ValueError):
            machine_connect.unseal(tampered + "." + mac, "enrol")
        with patch("time.time", return_value=time.time() + 901):
            with self.assertRaises(ValueError):
                machine_connect.unseal(token, "enrol")
        command = machine_connect.connect_command(token)
        self.assertTrue(
            command.startswith(
                "mkdir -p ~/.atlas && curl -fsSL https://atlas.example.org/api/atlas/connect.sh"
            )
        )
        self.assertTrue(
            command.endswith(
                "sh ~/.atlas/connect.sh https://atlas.example.org " + token
            )
        )
        self.assertTrue(machines.install_shown("Run:\n```bash\n" + command + "\n```"))
        # A miscopied token is replaced in place by the exact command.
        retyped = command[:-12] + "XXXXXXXXXXXX"
        answer = "Paste this:\n\n```bash\n" + retyped + "\n```\n\nThen tell me."
        fixed = machines.complete_answer(answer, {"laptop": command}, "en")
        self.assertEqual(fixed, answer.replace(retyped, command))
        self.assertEqual(
            machines.complete_answer("", {"laptop": command}, "en").count(command), 1
        )

    def test_relay_known_host_line_follows_the_dialed_address(self) -> None:
        key = "ssh-ed25519 " + "A" * 68
        self.assertEqual(
            machine_connect.known_host("wss://atlas.example.org/relay/", key),
            "[atlas.example.org]:443 " + key,
        )
        self.assertEqual(
            machine_connect.known_host("ws://edge:8081/relay/", key),
            "[edge]:8081 " + key,
        )


class ThisComputerTests(unittest.TestCase):
    """The desktop application relates this computer without a command to paste."""

    ORG = "11111111-1111-4111-8111-111111111111"
    MACHINE = "22222222-2222-4222-8222-222222222222"
    ORIGIN = "https://atlas.example"

    def post(self, body: object, origin: str = ORIGIN, status: int = 201) -> Any:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from services.orchestrator import machine_connect

        self.asked: list[tuple[str, dict[str, object]]] = []

        async def subject(request: object, client: object) -> str:
            return "alex@example.test"

        async def identity(*args: object) -> dict[str, object]:
            return {"memberships": [{"org_id": self.ORG, "role": "member"}]}

        async def member(
            broker: Any, method: str, tail: str, data: dict[str, object], **_: object
        ) -> tuple[int, dict[str, object]]:
            self.asked.append((broker.subject, data))
            if status != 201:
                return status, {"error": "runner_machine_limit"}
            return 201, {"id": self.MACHINE, "enrol_nonce": "once"}

        app = FastAPI()
        app.include_router(machine_connect.router)
        env = {
            "ATLAS_RELAY_PUBLIC_URL": "wss://atlas.example/relay/",
            "ATLAS_REMOTE_RUNNERS": "1",
            "ATLAS_PROJECT_ORIGIN": self.ORIGIN,
            "ATLAS_PROJECT_IDENTITY_SECRET": "s" * 40,
        }
        with (
            patch.dict(os.environ, env),
            patch("services.orchestrator.project_ui.verified_subject", subject),
            patch("services.orchestrator.project_ui.broker_identity", identity),
            patch("services.orchestrator.code_api.ExecutionBroker.member", member),
        ):
            reply = TestClient(app).post(
                "/api/atlas/this-computer",
                json=body,
                headers={"Origin": origin},
            )
            if reply.status_code == 200:
                self.claims = machine_connect.unseal(reply.json()["token"], "enrol")
        return reply

    def test_the_signed_in_member_gets_a_token_for_this_computer(self) -> None:
        reply = self.post({"name": "Alex laptop"})
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(reply.json()["origin"], self.ORIGIN)
        self.assertEqual(
            (self.claims["s"], self.claims["o"], self.claims["m"], self.claims["n"]),
            ("alex@example.test", self.ORG, self.MACHINE, "once"),
        )
        self.assertEqual(self.asked[0][1]["transport"], "relay")

    def test_another_site_or_a_wrong_request_gets_nothing(self) -> None:
        self.assertEqual(
            self.post({"name": "x"}, origin="https://evil.example").status_code, 403
        )
        self.assertEqual(self.asked, [])
        self.assertEqual(self.post({"name": "x", "org": "y"}).status_code, 400)
        refused = self.post({"name": "x"}, status=409)
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(refused.json(), {"error": "runner_machine_limit"})


class DialogueTests(unittest.TestCase):
    def test_an_approval_says_what_the_command_is_for(self) -> None:
        command = "ssh shop 'systemctl restart web'"
        plain = machines.approval_block("ada-mac", command, ".", "en")
        told = machines.approval_block(
            "ada-mac",
            command,
            ".",
            "en",
            "Restart the shop's site\nto load the change.",
        )
        self.assertEqual(
            told, "Restart the shop's site to load the change.\n\n" + plain
        )
        self.assertEqual(
            machines.approval_shown("Done so far.\n\n" + told),
            machines.approval_shown(plain),
        )

    def test_question_is_written_and_read_back_by_code(self) -> None:
        for lang in ("en", "fr", "de", "es", "it", "pt"):
            block = machines.approval_block(
                "ada-mac", "git push origin main", ".", lang
            )
            answer = "I need to publish the branch.\n\n" + block
            self.assertEqual(
                machines.approval_shown(answer),
                dict(machine="ada-mac", command="git push origin main", cwd="."),
            )
        block = machines.approval_block("ada-mac", "rm -rf build", "web", "fr")
        shown = machines.approval_shown(block)
        assert shown is not None
        self.assertEqual(shown["cwd"], "web")
        self.assertIsNone(machines.approval_shown("```bash\nrm -rf build\n```"))
        two = block + "\n\n" + machines.approval_block("ada-mac", "rm x", ".", "en")
        self.assertIsNone(machines.approval_shown(two))
        self.assertEqual(
            machines.complete_approvals("Done.", {"k": block}), "Done.\n\n" + block
        )
        self.assertEqual(machines.complete_approvals(block, {"k": block}), block)

    def test_an_approved_command_that_did_not_run_is_written_by_code(self) -> None:
        from services.orchestrator.code_mode import WORK_FAILURE, work_failure_reply
        from services.orchestrator.interactions import Interaction

        failures = {
            "k": dict(machine="portable", command="git push origin main", error="x")
        }
        block = machines.approval_block("portable", "git push origin main", ".", "fr")
        item = Interaction()
        item.state = "failed"
        item.work_failure = dict(
            category="approval_failed",
            answer=machines.approval_failure_answer(failures, "fr"),
            question=block,
        )
        reply = work_failure_reply(item, "fr")
        assert reply is not None
        words = WORK_FAILURE["fr"]
        self.assertTrue(reply.startswith("Non lancée sur **portable** : `git push"))
        self.assertIn(words["template"].format(reason=words["approval_failed"]), reply)
        self.assertTrue(reply.endswith(block))
        shown = machines.approval_shown(reply)
        assert shown is not None
        self.assertEqual(shown["command"], "git push origin main")
        for lang in ("en", "fr", "de", "es", "it"):
            self.assertIn("portable", machines.approval_failure_answer(failures, lang))

    def test_only_a_plain_yes_or_no_answers(self) -> None:
        for text in (
            "yes",
            "Oui",
            "oui !",
            "ok",
            "OK vas-y",
            "d'accord",
            "go ahead",
            "Sí",
            "ja",
            "yes please",
            "oui merci",
        ):
            with self.subTest(text=text):
                self.assertTrue(machines.consent(text))
        for text in ("no", "non", "non merci", "don't", "stop", "nein"):
            with self.subTest(text=text):
                self.assertIs(machines.consent(text), False)
        for text in (
            "yes but first run the tests and then push to the staging branch please",
            "what does this command do?",
            "",
            "pourquoi ?",
        ):
            with self.subTest(text=text):
                self.assertIsNone(machines.consent(text))


class FileTests(unittest.TestCase):
    def test_a_written_file_stays_in_the_project(self) -> None:
        command, snapshot = written_snapshot("./src/app.py", "print('hi')\n")
        self.assertEqual(command, "atlas-write src/app.py")
        digest = hashlib.sha256(snapshot).hexdigest()
        auth = dict(
            target=dict(transport="relay"),
            command=dict(command=command, code_digest=digest),
        )
        written = Broker.written(auth, snapshot)
        assert written is not None
        self.assertEqual(written["path"], "src/app.py")
        with self.assertRaises(RunnerError):
            Broker.written(dict(auth, target=dict()), snapshot)
        with self.assertRaises(RunnerError):
            Broker.written(
                dict(
                    auth,
                    command=dict(command="atlas-write other.py", code_digest=digest),
                ),
                snapshot,
            )
        for bad in ("/etc/passwd", "../x", "a/../../x", ".git/config", "."):
            with self.subTest(path=bad), self.assertRaises(Exception):
                written_snapshot(bad, "x")
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "project"
            root.mkdir()
            encoded = base64.b64encode(b"x = 1\n").decode()
            result = remote_process.write(root, dict(path="src/m.py", content=encoded))
            self.assertEqual((root / "src/m.py").read_text(), "x = 1\n")
            self.assertTrue(result["created"])
            (Path(folder) / "outside").mkdir()
            (root / "link").symlink_to(Path(folder) / "outside")
            for bad in ("link/x.py", "../outside/x.py", ".git/hooks/pre-commit"):
                with self.subTest(path=bad), self.assertRaises(ValueError):
                    remote_process.write(root, dict(path=bad, content=encoded))
            self.assertEqual(list((Path(folder) / "outside").iterdir()), [])


class EnvironmentTests(unittest.TestCase):
    def test_the_desktop_commands_come_before_the_persons_path(self) -> None:
        with patch.dict(os.environ, {"ATLAS_PATH_FIRST": "/opt/atlas-desktop/bin"}):
            found = remote_process.login_environment()["PATH"].split(os.pathsep)
        self.assertEqual(found[0], "/opt/atlas-desktop/bin")
        self.assertGreater(len(found), 1)
        with patch.dict(os.environ):
            os.environ.pop("ATLAS_PATH_FIRST", None)
            self.assertNotIn(
                "/opt/atlas-desktop/bin", remote_process.login_environment()["PATH"]
            )


class EnrolmentTests(unittest.TestCase):
    def test_enrolment_input_is_strict(self) -> None:
        valid = dict(
            nonce="n" * 43,
            host_key="ssh-ed25519 " + "A" * 68,
            user="ada",
            os="macos",
            arch="arm64",
            work_root="/Users/ada/My Projects/orbit",
        )
        self.assertEqual(Enrolment.model_validate(valid).work_root, valid["work_root"])
        for change in (
            dict(work_root="/"),
            dict(work_root="relative/path"),
            dict(work_root="/Users/ada/../x"),
            dict(work_root="/Users/ada/x\n"),
            dict(user="-oProxy"),
            dict(os="windows"),
            dict(nonce="short"),
            dict(arch="arm 64"),
            dict(extra=1),
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                Enrolment.model_validate(dict(valid, **change))
        self.assertEqual(valid_project_dir("/srv/app/"), "/srv/app")
        self.assertEqual(Enrolment.model_validate(valid).agent, "script")
        desktop = dict(valid, agent="atlas-desktop")
        self.assertEqual(Enrolment.model_validate(desktop).agent, "atlas-desktop")
        with self.assertRaises(ValueError):
            Enrolment.model_validate(dict(valid, agent="other"))
        # Windows: only through the desktop application, with a drive folder.
        windows = dict(
            valid, os="windows", agent="atlas-desktop", work_root="C:/Users/Ada/orbit"
        )
        self.assertEqual(
            Enrolment.model_validate(windows).work_root, "C:/Users/Ada/orbit"
        )
        for change in (
            dict(agent="script"),
            dict(work_root="/Users/ada/orbit"),
            dict(work_root="C:/"),
            dict(work_root="C:/Users/../x"),
        ):
            with self.subTest(windows=change), self.assertRaises(ValueError):
                Enrolment.model_validate(dict(windows, **change))
        with self.assertRaises(ValueError):
            Enrolment.model_validate(dict(desktop, work_root="C:/Users/Ada/orbit"))

    def test_a_windows_project_keeps_its_limits(self) -> None:
        root = "C:/Users/Ada/orbit"
        for command in (
            "cp notes.txt build/notes.txt",
            "mv src/a.py src/b.py",
            "cp notes.txt c:/users/ada/ORBIT/copy.txt",
        ):
            with self.subTest(inside=command):
                self.assertEqual(
                    decision(command, "auto", [], [], [], [], root), "auto_mode"
                )
        for command in (
            "cp notes.txt C:/Windows/System32/x",
            "cp notes.txt D:/backup/x",
            "cp notes.txt /Windows/x",
            "cp notes.txt C:relative.txt",
            "mv src ../elsewhere",
            "cp notes.txt C:/Users/Ada/orbit-other/x",
        ):
            with self.subTest(outside=command):
                self.assertEqual(
                    decision(command, "auto", [], [], [], [], root), "awaiting_approval"
                )


class StaleSessionTests(unittest.TestCase):
    """An idle session on a machine that is gone never blocks work elsewhere."""

    def remote(self) -> tuple[Any, list[dict[str, Any]], list[str]]:
        from services.retrieval.project_runners import RemoteWork

        saved: list[dict[str, Any]] = []
        audited: list[str] = []

        class Registry:
            def save(
                self, kind: str, value: dict[str, Any], create: bool = False
            ) -> None:
                saved.append(dict(value, kind=kind))

        remote: Any = RemoteWork.__new__(RemoteWork)
        remote.scope = object()
        remote.registry = Registry()
        remote.audit = lambda event, value: audited.append(event)
        return remote, saved, audited

    def test_an_unreachable_machine_closes_its_idle_session_here(self) -> None:
        from services.retrieval import project_runners
        from services.retrieval.project_identity import ProjectError

        remote, saved, audited = self.remote()
        session = dict(
            id="s1", work_session_id="w1", target_id=MACHINE, state="open", revision=1
        )
        with patch.object(
            project_runners,
            "close",
            side_effect=ProjectError(409, "machine_not_connected"),
        ):
            remote.settle_stale(session)
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["state"], "closed")
        self.assertEqual(saved[0]["cleanup"], "machine_not_connected")
        self.assertEqual(saved[0]["kind"], "sessions")
        self.assertEqual(audited, ["runner_session_closed"])

    def test_a_reachable_machine_is_closed_by_the_usual_path(self) -> None:
        from services.retrieval import project_runners

        remote, saved, audited = self.remote()
        session = dict(
            id="s1", work_session_id="w1", target_id=MACHINE, state="open", revision=1
        )
        with patch.object(
            project_runners, "close", return_value=dict(state="closed")
        ) as closed:
            remote.settle_stale(session)
        closed.assert_called_once()
        self.assertEqual(saved, [])


class NativeHelperTests(unittest.TestCase):
    """A computer connected by the desktop application is driven without Python."""

    class Link:
        def __init__(self, native: bool, answer: str) -> None:
            self.sent: list[tuple[str, bytes | None]] = []
            self.is_native, self.answer = native, answer

        def relayed(self) -> bool:
            return True

        def native(self) -> bool:
            return self.is_native

        def run(self, command: str, data: bytes | None = None, **_: Any) -> bytes:
            self.sent.append((command, data))
            return self.answer.encode()

    def auth(self) -> dict[str, Any]:
        return dict(
            org_id=MACHINE,
            project_id=MACHINE,
            session=dict(id=MACHINE),
            target=dict(transport="relay", work_root=FOLDER),
        )

    def test_the_desktop_application_gets_its_own_command(self) -> None:
        broker = Broker.__new__(Broker)
        for native, expected in ((True, "atlas-bridge helper"), (False, "python3 -c ")):
            link = self.Link(native, json.dumps(dict(state="running")))
            found = broker.helper(link, FOLDER, dict(operation="status"), self.auth())  # type: ignore[arg-type]
            self.assertEqual(found["state"], "running")
            command, data = link.sent[0]
            self.assertTrue(command.startswith(expected), command)
            assert data is not None
            request = json.loads(data)
            self.assertEqual(request["root"], FOLDER)
            self.assertTrue(request["in_place"])
            self.assertTrue(request["control"].startswith("~/.atlas/runs/"))

    def test_the_probe_asks_the_application_and_checks_the_system(self) -> None:
        from services.runner.ssh import SSH

        with tempfile.TemporaryDirectory() as folder:
            target = dict(
                id=MACHINE,
                transport="relay",
                agent="atlas-desktop",
                os="macos",
                work_root=FOLDER,
            )
            ssh = SSH(None, Path(folder), MACHINE, target)  # type: ignore[arg-type]
            answer = dict(
                os="macos",
                arch="aarch64",
                free_bytes=5,
                git="git version 2",
                agent="atlas-desktop",
            )
            with patch.object(
                SSH, "run", return_value=json.dumps(answer).encode()
            ) as run:
                found = ssh.probe()
            run.assert_called_once_with("atlas-bridge probe")
            self.assertEqual(
                found,
                dict(
                    status="available",
                    os="macos",
                    arch="aarch64",
                    free_bytes=5,
                    git="git version 2",
                ),
            )
            with patch.object(
                SSH, "run", return_value=json.dumps(dict(answer, os="linux")).encode()
            ):
                with self.assertRaises(RunnerError):
                    ssh.probe()
            plain = dict(target, agent="script")
            self.assertFalse(SSH(None, Path(folder), MACHINE, plain).native())  # type: ignore[arg-type]

    def test_forgetting_a_session_only_removes_atlas_records(self) -> None:
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.dict(os.environ, {"HOME": folder}),
        ):
            project = Path(folder) / "orbit"
            project.mkdir()
            (project / "keep.txt").write_text("mine")
            runs = Path(folder) / ".atlas/runs/session"
            runs.mkdir(parents=True)
            (runs / "state.json").write_text("{}")
            found = remote_process.main(
                dict(root=str(project), control=str(runs), operation="forget")
            )
            self.assertEqual(found, dict(state="closed"))
            self.assertFalse(runs.exists())
            self.assertTrue((project / "keep.txt").exists())
            remote_process.main(
                dict(root=str(project), control=str(project), operation="forget")
            )
            self.assertTrue((project / "keep.txt").exists())


class ScriptTests(unittest.TestCase):
    def test_connect_script_parses_and_pins_every_download(self) -> None:
        script = ROOT / "services/runner/connect.sh"
        subprocess.run(["sh", "-n", str(script)], check=True)
        text = script.read_text()
        self.assertIn("VERSION=" + machine_connect.UPTERM_VERSION, text)
        for platform in ("darwin_amd64", "darwin_arm64", "linux_amd64", "linux_arm64"):
            self.assertRegex(text, "SUM_" + platform + "=[0-9a-f]{64}\n")
        self.assertIn("--no-forwarding", text)
        self.assertNotIn("--allow-forwarding", text)
        self.assertNotIn("sudo", text.replace("use sudo", ""))

    def test_persistent_mode_writes_a_user_service_only(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            atlas = Path(home, ".atlas")
            atlas.mkdir()
            Path(atlas, "machine.json").write_text(json.dumps(dict(folder="/srv/app")))
            fake = Path(home, "bin")
            fake.mkdir()
            upterm = atlas / "bin"
            upterm.mkdir()
            (upterm / ("upterm-" + machine_connect.UPTERM_VERSION)).write_text(
                "#!/bin/sh\n"
            )
            (upterm / ("upterm-" + machine_connect.UPTERM_VERSION)).chmod(0o755)
            reply = subprocess.run(
                ["sh", str(ROOT / "services/runner/connect.sh"), "--persistent"],
                env=dict(os.environ, HOME=home, ATLAS_CONNECT_DRY_RUN="1"),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(reply.returncode, 0, reply.stderr)
            unit = Path(home, ".config/systemd/user/atlas-connect.service")
            self.assertIn("connect.sh --service", unit.read_text())
            self.assertIn("--stop", reply.stdout)


if __name__ == "__main__":
    unittest.main()
