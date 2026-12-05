"""REQ-PROJ-08: browser contract fixtures; live acceptance is a separate runner."""

from __future__ import annotations

import json
import base64
from pathlib import Path
import unittest
from typing import Any

from playwright.sync_api import Route, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
ORG = "10000000-0000-4000-8000-000000000001"
PROJECT = "20000000-0000-4000-8000-000000000001"
CONVERSATION = "30000000-0000-4000-8000-000000000001"
SESSION = "40000000-0000-4000-8000-000000000001"
VERSION = "50000000-0000-4000-8000-000000000001"
DELIVERABLE = "60000000-0000-4000-8000-000000000001"
BASE = f"/api/atlas/orgs/{ORG}/projects/{PROJECT}"


class ProjectComposerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.playwright = sync_playwright().start()
        self.browser = self.playwright.chromium.launch(args=["--no-sandbox"])
        self.context = self.browser.new_context()
        self.page = self.context.new_page()
        self.calls: list[tuple[str, str, Any]] = []
        self.projects: list[dict[str, str]] = [{"id": PROJECT, "name": "Example"}]
        self.turns: list[dict[str, Any]] = []
        self.deliverables: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.approvals: list[dict[str, Any]] = []
        self.errors: list[str] = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.context.route("**/*", self.respond)
        self.context.add_init_script(
            "if (!localStorage.getItem('locale')) localStorage.setItem('locale','en');"
            "window.atlasSideView={close(){},open(value){window.preview=value;}};"
        )

    def tearDown(self) -> None:
        self.context.close()
        self.browser.close()
        self.playwright.stop()
        self.assertEqual(self.errors, [])

    def respond(self, route: Route) -> None:
        from urllib.parse import urlsplit

        path = urlsplit(route.request.url).path
        method = route.request.method
        body = route.request.post_data_json if method == "POST" else None
        self.calls.append((path, method, body))
        if path == "/project-mode":
            route.fulfill(
                content_type="text/html; charset=utf-8",
                body='<html><body><script src="/locale.js"></script>'
                '<script src="/client.js"></script></body></html>',
            )
            return
        if path in {"/locale.js", "/client.js"}:
            filename = (
                "project_locale.js" if path == "/locale.js" else "project_mode.js"
            )
            route.fulfill(
                content_type="text/javascript; charset=utf-8",
                body=(
                    "window.atlasProjectProfile = " + json.dumps(self.profile()) + ";\n"
                    if path == "/client.js"
                    else ""
                )
                + (ROOT / "services/orchestrator" / filename).read_text(),
            )
            return
        if path == "/static/atlas/vendor/marked/marked.esm.js":
            route.fulfill(
                content_type="text/javascript; charset=utf-8",
                body=(
                    ROOT / "services/orchestrator/static/vendor/marked/marked.esm.js"
                ).read_text(),
            )
            return
        value: Any = {"items": [], "next_cursor": None}
        if path == "/api/atlas/me":
            value = {
                "memberships": [
                    {"org_id": ORG, "role": "member", "name": "Orion organization"}
                ]
            }
        elif path == "/api/v1/auths/":
            value = {"id": "synthetic-browser-user"}
        elif path == f"/api/atlas/orgs/{ORG}/projects":
            if method == "POST":
                assert isinstance(body, dict)
                created = {
                    "id": "20000000-0000-4000-8000-000000000002",
                    "name": body["name"],
                    "updated_at": "2026-10-29T10:00:00Z",
                }
                self.projects.append(created)
                value = created
            else:
                value["items"] = self.projects
        elif path == BASE:
            value = {"id": PROJECT, "default_action": "chat"}
        elif path == BASE + "/conversations":
            value["items"] = [{"id": CONVERSATION, "title": "Document discussion"}]
        elif path.endswith("/turns"):
            value["items"] = self.turns
        elif path == BASE + f"/deliverables/{DELIVERABLE}/preview":
            route.fulfill(
                content_type="image/png",
                headers={"Set-Cookie": "atlas_session=synthetic"},
                body=self.png,
            )
            return
        elif path == BASE + "/files":
            value["items"] = [
                {
                    "id": VERSION,
                    "version_id": VERSION,
                    "folder_id": VERSION,
                    "relative_path": "Notes.md",
                    "locality": "server",
                    "index_status": "ready",
                    "availability": "retained",
                }
            ]
        elif path == BASE + "/deliverables":
            value["items"] = self.deliverables
        elif path == BASE + "/instructions":
            value = {"version": 1, "text": "Keep originals"}
        elif path.endswith("/ledger/summary"):
            value = {
                "local": {"known": False},
                "server": {"files": 1, "bytes": 12},
                "model": {"calls": 0, "payload_bytes": 0, "unique_source_bytes": 0},
                "produced": {"files": 0, "bytes": 0},
                "as_of_seq": 0,
            }
        elif path.endswith("/context"):
            value = {
                "context_manifest": {
                    "coverage": {
                        "selected_units": 1,
                        "total_units": 1,
                        "unit": "paragraphs",
                        "complete": True,
                        "warnings": [],
                    }
                }
            }
        elif "/work-sessions" in path:
            value = {
                "id": SESSION,
                "conversation_id": CONVERSATION,
                "base_file_versions": [{"file_id": VERSION, "version_id": VERSION}],
                "state": "ready",
                "pending_approvals": self.approvals,
                "environment": {"workspace_id": SESSION},
                "effective_limits": {
                    "tool_calls": 10,
                    "wall_seconds": 300,
                    "cost_eur": 0.3,
                },
            }
        elif path.endswith("/decision"):
            value = {"decision": "denied"}
        elif path.endswith("/events"):
            after = int(urlsplit(route.request.url).query.split("=")[-1])
            route.fulfill(
                content_type="text/event-stream",
                body="".join(
                    "data: " + json.dumps(event) + "\n\n"
                    for event in self.events
                    if event["seq"] > after
                ),
            )
            return
        elif path == "/v1/chat/completions":
            assert isinstance(body, dict)
            self.turns = [
                {
                    "id": VERSION,
                    "request_id": SESSION,
                    "action": body["project_action"],
                    "state": "completed",
                    "content_refs": [
                        {"kind": "answer", "text": "Useful 59-site answer"}
                    ],
                }
            ]
            route.fulfill(
                content_type="text/event-stream",
                body='data: {"choices":[{"delta":{"content":"Useful 59-site answer"}}]}\r\n\r\ndata: [DONE]\r\n\r\n',
            )
            return
        route.fulfill(json=value)

    @staticmethod
    def profile() -> str:
        from packages.profiles import PROFILES

        return PROFILES[0]

    def test_client_receives_the_published_server_profile(self) -> None:
        from services.orchestrator.project_ui import project_asset

        response = project_asset("client.js")
        self.assertTrue(
            bytes(response.body)
            .decode()
            .startswith(
                "window.atlasProjectProfile = " + json.dumps(self.profile()) + ";"
            )
        )

    def mount(self, extra: str = "") -> None:
        self.page.goto(
            f"http://127.0.0.1:18790/project-mode?org={ORG}&project={PROJECT}&conversation={CONVERSATION}"
            + extra
        )
        self.page.locator("[data-send]:not([disabled])").wait_for()

    def test_work_verification_is_next_to_replayed_answer(self) -> None:
        from playwright.sync_api import expect

        self.turns = [
            dict(
                id="verified-turn",
                request_id="request",
                action="work",
                state="completed",
                content_refs=[dict(kind="answer", text="Proposed repair")],
            )
        ]
        for status in ("failed", "not_run", "passed"):
            self.events = [
                dict(
                    org_id=ORG,
                    project_id=PROJECT,
                    version=1,
                    seq=1,
                    request_id="request",
                    type="recap",
                    status="completed",
                    label="Work turn complete",
                    output=dict(
                        text="Proposed repair",
                        verification=dict(
                            status=status,
                            command="pytest",
                            exit_code=1 if status == "failed" else 0,
                            reason="Recorded command evidence",
                        ),
                    ),
                )
            ]
            self.mount()
            badge = self.page.locator(
                '.atlas-project-turn [data-verification="' + status + '"]'
            )
            expect(badge).to_contain_text("Verification: " + status)
            expect(badge).to_contain_text("pytest exited")
            expect(
                self.page.locator(
                    '.atlas-project-activity [data-verification="' + status + '"]'
                )
            ).to_have_count(1)

    def test_organization_name_is_display_only(self) -> None:
        self.mount()
        organization = self.page.get_by_role(
            "combobox", name="Organization", exact=True
        )
        self.assertEqual(organization.input_value(), ORG)
        self.assertEqual(
            organization.locator("option:checked").inner_text(), "Orion organization"
        )
        self.assertEqual(
            organization.locator("option:checked").get_attribute("title"), ORG
        )
        self.assertIn("org=" + ORG, self.page.url)

    def test_live_citation_check_rejects_residual_url_text(self) -> None:
        from project_acceptance import check_chat

        text = f"42 northern and 17 southern sites; 59 sites, EUR59000; 15 December 2026. [1]({BASE}/sources/{'a' * 64})(https://rag.example.com/doc/1), [2]({BASE}/sources/{'b' * 64})."
        self.turns = [
            dict(
                id="citation-turn",
                action="chat",
                state="completed",
                content_refs=[dict(kind="answer", text=text)],
            )
        ]
        self.deliverables = [
            {
                "id": DELIVERABLE,
                "turn_id": "request",
                "request_id": "request",
                "file_version_id": "70000000-0000-4000-8000-000000000001",
                "filename": "chart.png",
                "download_route": BASE + f"/deliverables/{DELIVERABLE}/download",
            }
        ]
        self.mount()
        with self.assertRaisesRegex(AssertionError, "https://rag.example.com"):
            check_chat(self.page, {})

    def test_cancel_uses_current_execution_request_on_first_post(self) -> None:
        active = "60000000-0000-4000-8000-000000000001"
        self.mount("&session=" + SESSION)

        def session_response(route: Route) -> None:
            route.fulfill(
                json=dict(
                    id=SESSION,
                    conversation_id=CONVERSATION,
                    state="running",
                    lease=dict(request_id=active),
                    pending_approvals=[],
                    base_file_versions=[],
                )
            )

        self.context.route("**/work-sessions/" + SESSION, session_response)
        self.page.locator("[data-stop]:not([disabled])").wait_for(timeout=10000)
        self.page.locator("[data-stop]").click()
        self.page.wait_for_timeout(200)
        calls = [
            body
            for path, method, body in self.calls
            if path.endswith("/cancel") and method == "POST"
        ]
        self.assertEqual(calls, [dict(request_id=active)])

    def test_cancelled_turn_reason_and_unknown_usage_survive_reload(self) -> None:
        self.turns = [
            dict(
                id="cancelled-turn",
                action="work",
                state="cancelled",
                content_refs=[dict(kind="answer", text="Work cancelled by request")],
                usage=dict(cost_eur=0.02, unknown_eur=0.3, reserved_eur=0),
            )
        ]
        self.mount()
        self.page.reload()
        self.page.locator("[data-send]:not([disabled])").wait_for()
        text = self.page.locator("[data-turn=cancelled-turn]").inner_text()
        self.assertIn("Work cancelled by request", text)
        self.assertIn("Cost EUR: 0.02", text)
        self.assertIn("Unknown usage reservation EUR: 0.3", text)

    def test_failed_work_reason_survives_reload(self) -> None:
        self.turns = [
            {
                "id": "failed-work",
                "action": "work",
                "state": "failed",
                "content_refs": [
                    {"kind": "answer", "text": "Work failed: loop_detected"}
                ],
            }
        ]
        self.mount()
        for reload in (False, True):
            if reload:
                self.page.reload()
                self.page.locator("[data-send]:not([disabled])").wait_for()
            turn = self.page.locator('[data-turn="failed-work"]')
            self.assertIn("Failed", turn.inner_text())
            self.assertIn("loop_detected", turn.inner_text())
            self.assertNotIn("Completed", turn.inner_text())

    def test_explicit_scope_selection_and_enter_submit(self) -> None:
        self.mount()
        self.page.locator(".atlas-project-file input").check()
        self.page.get_by_role("textbox", name="Message", exact=True).fill(
            "Summarize both sources"
        )
        self.page.get_by_role("textbox", name="Message", exact=True).press("Enter")
        self.page.get_by_text("Useful 59-site answer", exact=True).wait_for()
        request = next(
            body for path, _, body in self.calls if path == "/v1/chat/completions"
        )
        self.assertEqual(request["file_version_ids"], [VERSION])
        self.assertEqual(
            (request["org_id"], request["project_id"], request["conversation_id"]),
            (ORG, PROJECT, CONVERSATION),
        )
        self.assertEqual(request["project_action"], "chat")
        from services.orchestrator.chat_schema import ChatRequest

        from services.retrieval.project_work_contract import validate

        validate("ProjectChatRequest", request)
        parsed = ChatRequest.model_validate(request)
        self.assertEqual(parsed.project_id, PROJECT)

    def test_running_turn_clears_composer_and_keeps_visible_activity(self) -> None:
        self.mount()
        self.page.evaluate("""() => {
          const original = window.fetch;
          window.fetch = async (...args) => {
            const response = await original(...args);
            if (String(args[0]) === '/v1/chat/completions') {
              await new Promise(resolve => window.releaseProjectReply = resolve);
            }
            return response;
          };
        }""")
        message = self.page.get_by_role("textbox", name="Message", exact=True)
        message.fill("Prepare the fictional budget summary")
        self.page.locator("[data-send]").click()
        self.page.wait_for_function("Boolean(window.releaseProjectReply)")
        self.assertEqual(message.input_value(), "")
        self.assertIn(
            "Atlas is thinking", self.page.locator("[data-running]").inner_text()
        )
        self.assertTrue(self.page.locator("[data-stop]:not([hidden])").is_visible())
        self.page.evaluate("window.releaseProjectReply()")
        self.page.locator("[data-send]:not([disabled])").wait_for()

    def test_project_locale_follows_host_locale_and_browser_fallback(self) -> None:
        self.context.add_init_script("localStorage.setItem('locale','fr-FR');")
        self.mount()
        self.assertEqual(
            self.page.get_by_role("button", name="Envoyer", exact=True).count(), 1
        )

    def test_new_project_dialog_is_centered_and_keyboard_operable(self) -> None:
        self.mount()
        self.page.get_by_role("button", name="New project", exact=True).click()
        dialog = self.page.get_by_role("dialog")
        self.assertTrue(
            dialog.evaluate("node => getComputedStyle(node).position === 'fixed'")
        )
        dialog.get_by_role("textbox", name="Name", exact=True).fill("Quartz")
        dialog.get_by_role("textbox", name="Name", exact=True).press("Escape")
        self.assertEqual(self.page.get_by_role("dialog").count(), 0)
        self.page.get_by_role("button", name="New project", exact=True).click()
        self.page.get_by_role("textbox", name="Name", exact=True).fill("Quartz")
        self.page.get_by_role("textbox", name="Name", exact=True).press("Enter")
        self.page.get_by_role("dialog").wait_for(state="detached")
        self.assertEqual(
            self.page.locator("[data-sidebar-project]").first.inner_text(), "Quartz"
        )

    def test_send_waits_for_canonical_transcript_finalization(self) -> None:
        self.mount()
        self.page.evaluate("""() => {
          const original = window.fetch; let submitted = false;
          window.fetch = async (...args) => {
            if (String(args[0]) === '/v1/chat/completions') submitted = true;
            const response = await original(...args);
            if (submitted && String(args[0]).endsWith('/turns')) {
              const json = response.json.bind(response);
              response.json = async () => { const value = await json(); await new Promise(resolve => window.releaseTranscript = resolve); return value; };
            }
            return response;
          };
        }""")
        self.page.get_by_role("textbox", name="Message", exact=True).fill(
            "Summarize both sources"
        )
        self.page.locator("[data-send]").click()
        self.page.wait_for_function("Boolean(window.releaseTranscript)")
        self.assertFalse(self.page.locator("[data-send]").is_enabled())
        self.page.evaluate("window.releaseTranscript()")
        self.page.locator("[data-send]:not([disabled])").wait_for()
        self.assertIn(
            "Useful 59-site answer",
            self.page.locator(".atlas-project-transcript").inner_text(),
        )

    def test_work_reload_restores_selected_versions(self) -> None:
        self.mount("&session=" + SESSION)
        self.assertTrue(self.page.locator(".atlas-project-file input").is_checked())
        self.assertEqual(
            self.page.locator("[data-action=work]").get_attribute("aria-pressed"),
            "true",
        )
        self.page.reload()
        self.page.locator("[data-send]:not([disabled])").wait_for()
        self.assertTrue(self.page.locator(".atlas-project-file input").is_checked())
        self.assertFalse(
            any(
                method == "POST" and path.endswith("/work-sessions")
                for path, method, _ in self.calls
            )
        )

    def test_replay_deduplicates_and_filters_other_conversations(self) -> None:
        self.turns = [
            {
                "id": VERSION,
                "request_id": SESSION,
                "action": "chat",
                "state": "completed",
                "content_refs": [],
            }
        ]
        self.events = [
            dict(
                org_id=ORG,
                project_id=PROJECT,
                request_id=request,
                seq=seq,
                version=1,
                type="tool",
                text=text,
            )
            for seq, request, text in [
                (1, SESSION, "Owned event"),
                (2, VERSION, "Foreign event"),
            ]
        ]
        self.mount()
        self.page.get_by_text("Owned event", exact=True).wait_for()
        self.page.wait_for_timeout(1800)
        self.assertEqual(self.page.locator("[data-event-seq]").count(), 1)
        self.assertEqual(self.page.get_by_text("Foreign event", exact=True).count(), 0)
        self.page.reload()
        self.page.get_by_text("Owned event", exact=True).wait_for()
        self.assertEqual(self.page.locator("[data-event-seq]").count(), 1)

    def test_approval_is_explicit_digest_bound_and_single_use(self) -> None:
        approval = dict(
            id=VERSION,
            action_kind="delete",
            paths=["Notes.md"],
            destination={"kind": "server"},
            maximum_bytes=12,
            expires_at="2099-01-01T00:00:00Z",
            decision="pending",
            action_digest="synthetic-digest",
        )
        self.approvals = [approval]
        self.turns = [
            dict(
                id=VERSION,
                request_id=SESSION,
                action="work",
                state="running",
                content_refs=[],
            )
        ]
        self.events = [
            dict(
                org_id=ORG,
                project_id=PROJECT,
                request_id=SESSION,
                seq=1,
                version=1,
                type="approval",
                output={"approval": approval},
            )
        ]
        self.mount("&session=" + SESSION)
        card = self.page.locator(".atlas-project-activity [data-approval]")
        self.assertTrue(
            card.get_by_role("button", name="Deny", exact=True).is_enabled()
        )
        card.get_by_role("button", name="Deny", exact=True).click()
        self.page.get_by_text(
            "Decision recorded; execution is separate", exact=True
        ).wait_for()
        self.assertFalse(
            card.get_by_role("button", name="Accept", exact=True).is_enabled()
        )
        decisions = [body for path, _, body in self.calls if path.endswith("/decision")]
        self.assertEqual(
            decisions, [{"allow": False, "action_digest": "synthetic-digest"}]
        )

    def test_verified_image_deliverable_renders_inline_with_download_link(self) -> None:
        from playwright.sync_api import expect

        self.png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8AA"
            "AwAA/AL+4m1AAAAASUVORK5CYII="
        )
        preview = BASE + f"/deliverables/{DELIVERABLE}/preview"
        download = BASE + f"/deliverables/{DELIVERABLE}/download"
        self.turns = [
            dict(
                id="image-turn",
                request_id="request",
                action="work",
                state="completed",
                content_refs=[
                    dict(
                        kind="answer",
                        text=f"Here is the chart. [Download chart.png]({download}) · ![chart.png]({preview})",
                    )
                ],
            )
        ]
        self.mount()
        image = self.page.locator(".atlas-project-turn .answer img")
        expect(image).to_be_visible()
        self.assertGreater(image.evaluate("element => element.naturalWidth"), 0)
        self.assertGreater(image.evaluate("element => element.naturalHeight"), 0)
        self.assertEqual(image.get_attribute("src"), preview)
        download_link = self.page.get_by_role("link", name="Download chart.png")
        self.assertEqual(
            download_link.get_attribute("href"),
            self.page.url.split("/project-mode")[0] + download,
        )

    def test_file_preview_stays_scoped_and_local_inventory_unknown(self) -> None:
        self.mount()
        self.page.locator(".atlas-project-right").get_by_role(
            "button", name="Preview", exact=True
        ).click()
        preview = self.page.evaluate("window.preview")
        self.assertEqual(preview["kind"], "markdown")
        self.assertIn(
            BASE + "/files/" + VERSION + "/content?version=" + VERSION, preview["src"]
        )
        self.page.locator('[data-ledger-tab="local"]').click()
        self.assertIn("Unknown", self.page.get_by_role("tabpanel").inner_text())
        self.assertNotIn("Files: 0", self.page.get_by_role("tabpanel").inner_text())

    def test_readable_coverage_and_version_tooltips(self) -> None:
        self.page.route(
            "**/context",
            lambda route: route.fulfill(
                json={
                    "passages": [
                        {
                            "version_id": VERSION,
                            "locator": {"kind": "text", "start": 0, "end": 117},
                        }
                    ],
                    "context_manifest": {
                        "coverage": {
                            "selected_units": 3,
                            "total_units": 3,
                            "unit": "pages",
                            "complete": True,
                            "warnings": [],
                        }
                    },
                }
            ),
        )
        self.mount()
        panel = self.page.locator(".atlas-project-right")
        panel.get_by_text("Coverage: 3 of 3 pages", exact=True).wait_for()
        self.assertIn("3 of 3 pages", panel.inner_text())
        self.assertIn("text, characters 0–117", panel.inner_text())
        self.assertNotIn(VERSION, panel.inner_text())
        self.assertEqual(panel.locator(f'[title="{VERSION}"]').count(), 2)
        self.assertIn("Instructions version: v1", panel.inner_text())

    def test_source_preview_names_file_and_locator(self) -> None:
        source = BASE + "/sources/" + "a" * 64
        self.turns = [
            dict(
                id=VERSION,
                request_id=SESSION,
                action="chat",
                content_refs=[
                    dict(kind="answer", text=f"59 sites [[1]({source}), [2]({source})]")
                ],
            )
        ]
        self.page.route(
            "**/sources/*",
            lambda route: route.fulfill(
                json={
                    "file_id": VERSION,
                    "version_id": VERSION,
                    "text": "59 sites",
                    "locator": {"kind": "text", "start": 0, "end": 117},
                }
            ),
        )
        self.mount()
        self.page.get_by_role("link", name="1", exact=True).click()
        self.page.wait_for_function("window.preview != null")
        preview = self.page.evaluate("window.preview")
        self.assertEqual(preview["title"], "Notes.md · text, characters 0–117")
        self.assertEqual(preview["content"], "59 sites")

    def test_error_banner_is_localized_with_details_on_demand(self) -> None:
        self.context.add_init_script("localStorage.setItem('locale','fr')")
        self.page.route(
            "**/v1/chat/completions",
            lambda route: route.fulfill(
                status=503,
                json={"error": "provider_error", "message": "Diagnostic detail"},
            ),
        )
        self.mount()
        self.page.get_by_role("textbox", name="Message", exact=True).fill(
            "Résume les fichiers"
        )
        self.page.locator("[data-send]").click()
        notice = self.page.locator(".atlas-project-notice")
        notice.get_by_text(
            "Le service est temporairement indisponible.", exact=True
        ).wait_for()
        self.assertFalse(notice.locator("pre").is_visible())
        notice.get_by_text("Détails", exact=True).click()
        self.assertTrue(notice.locator("pre").is_visible())
        self.assertIn("Diagnostic detail", notice.locator("pre").inner_text())

    def test_all_locale_labels_are_complete(self) -> None:
        self.mount()
        locales = self.page.evaluate(
            "({keys:atlasProjectLocale.keys,rows:atlasProjectLocale.rows})"
        )
        self.assertEqual(set(locales["rows"]), {"en", "fr", "de", "es", "it"})
        for row in locales["rows"].values():
            self.assertEqual(len(row), len(locales["keys"]))
            self.assertTrue(all(row))
        for language, label in [
            ("fr", "Envoyer"),
            ("de", "Senden"),
            ("es", "Enviar"),
            ("it", "Invia"),
        ]:
            self.page.evaluate(
                "language => localStorage.setItem('locale', language)", language
            )
            self.page.reload()
            self.page.locator("[data-send]:not([disabled])").wait_for()
            self.assertEqual(self.page.locator("[data-send]").inner_text(), label)

    def test_decoded_response_from_old_scope_cannot_restore_content(self) -> None:
        self.mount()
        self.turns = [
            dict(
                id=VERSION,
                request_id=SESSION,
                action="chat",
                state="completed",
                content_refs=[dict(kind="answer", text="Old scope private answer")],
            )
        ]
        self.page.evaluate("""() => {
          const original = window.fetch; let delay = true;
          window.fetch = async (...args) => {
            const response = await original(...args);
            if (delay && String(args[0]).endsWith('/turns')) {
              delay = false; const json = response.json.bind(response);
              response.json = async () => { const value = await json(); await new Promise(resolve => window.releaseOld = resolve); return value; };
            }
            return response;
          };
        }""")
        self.page.wait_for_function("Boolean(window.releaseOld)")
        self.page.get_by_label("Project", exact=True).select_option("")
        self.page.evaluate("window.releaseOld()")
        self.page.wait_for_timeout(100)
        self.assertEqual(self.page.locator(".atlas-project-transcript").count(), 0)
        self.assertNotIn(
            "Old scope private answer", self.page.locator("body").inner_text()
        )

    def test_invalid_selector_fails_closed_without_chat_request(self) -> None:
        self.page.goto(f"http://127.0.0.1:18790/project-mode?org={ORG}&project=invalid")
        self.page.get_by_role("alert").wait_for()
        self.assertEqual(self.page.locator("[data-send]").count(), 0)
        self.assertFalse(
            any(path == "/v1/chat/completions" for path, _, _ in self.calls)
        )

    def test_expired_approval_stays_disabled(self) -> None:
        approval = dict(
            id=VERSION,
            action_kind="delete",
            paths=["Notes.md"],
            destination={"kind": "server"},
            maximum_bytes=12,
            expires_at="2000-01-01T00:00:00Z",
            decision="pending",
            action_digest="synthetic-digest",
        )
        self.approvals = [approval]
        self.mount("&session=" + SESSION)
        card = self.page.locator(".atlas-project-right [data-approval]")
        self.assertFalse(
            card.get_by_role("button", name="Accept", exact=True).is_enabled()
        )
        self.assertFalse(
            card.get_by_role("button", name="Deny", exact=True).is_enabled()
        )
        self.assertFalse(any(path.endswith("/decision") for path, _, _ in self.calls))

    def test_unknown_usage_is_not_presented_as_free(self) -> None:
        self.turns = [
            dict(
                id=VERSION,
                request_id=SESSION,
                action="work",
                state="completed",
                content_refs=[],
                usage=dict(cost_eur=0, unknown_eur=0.3, reserved_eur=0.1),
            )
        ]
        self.mount()
        text = self.page.locator(".atlas-project-transcript").inner_text()
        self.assertIn("Unknown usage reservation EUR: 0.3", text)
        self.assertIn("Active reservation EUR: 0.1", text)
