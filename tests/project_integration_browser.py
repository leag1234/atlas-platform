"""REQ-PROJ-08 owner UI ruling, 2026-10-27: keyless browser regressions.

Synthetic HTTP fixtures exercise only the UI, not provider execution or storage.
The separate local-stack capture supplies pinned-host integration evidence.
"""

from __future__ import annotations

import json
import unittest
from email.parser import BytesParser
from email import policy
from uuid import uuid4
from typing import Any
from urllib.parse import urlsplit

from playwright.sync_api import Error, Route, expect

import project_composer_browser as fixture
from project_composer_browser import (
    BASE,
    CONVERSATION,
    ORG,
    PROJECT,
    ROOT,
    SESSION,
    VERSION,
)

# The conversation a first message opens in the sent-message tests.
OPENED = "30000000-0000-4000-8000-000000000002"
UNSENT = "atlas-project-unsent:synthetic-browser-user"


class ProjectIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.locale = "fr-FR"
        self.project_items = [
            dict(
                id=f"20000000-0000-4000-8000-{index:012}",
                name=name,
                updated_at="2026-10-26T12:00:00Z",
                revision=1,
            )
            for index, name in enumerate(
                ["Annual report", "Website", "Budget 2027", "Team guide"], 1
            )
        ]
        self.folder_revision = 0
        self.file_items: list[dict[str, Any]] = [
            dict(
                id=VERSION,
                version_id=VERSION,
                folder_id=VERSION,
                relative_path="Notes.md",
                locality="server",
                index_status="ready",
                availability="retained",
            )
        ]
        self.memory: list[dict[str, Any]] = []
        self.deliverables: list[dict[str, Any]] = []
        self.repositories: list[dict[str, Any]] = []
        self.import_approvals: list[dict[str, Any]] = []
        self.waiting: list[Route] = []
        self.fixture = fixture.ProjectComposerTests()
        self.fixture.setUp()
        self.context = self.fixture.context
        self.page = self.fixture.page
        self.calls = self.fixture.calls
        self.turns = self.fixture.turns
        self.events = self.fixture.events
        self.approvals = self.fixture.approvals
        self.context.unroute("**/*")
        self.context.route("**/*", self.respond)
        self.context.add_init_script(
            "localStorage.removeItem('locale');"
            "Object.defineProperty(navigator,'language',{value:'fr-FR'});"
        )

    def tearDown(self) -> None:
        # A request still waiting at the fake server is closed with the test.
        for route in self.waiting:
            try:
                route.abort()
            except Error:
                pass
        self.fixture.tearDown()

    def mount(self, extra: str = "") -> None:
        self.fixture.mount(extra)

    def open_project(self) -> None:
        self.open_projects()
        self.page.locator(f'[data-project-card="{PROJECT}"]').click()
        expect(self.page.locator('[data-view="project"]')).to_be_visible()

    def respond(self, route: Route) -> None:
        path = urlsplit(route.request.url).path
        if path in {"/", "/admin/settings"}:
            route.fulfill(
                content_type="text/html",
                body="""<!doctype html><html lang="en"><head>
                <link rel="stylesheet" href="/project-mode/style.css">
                <style>body{margin:0}#sidebar{position:fixed;width:250px;height:100vh}
                #chat-container{margin-left:250px;height:100vh}</style>
                <script defer src="/locale.js"></script><script defer src="/client.js"></script>
                </head><body><div style="display:contents"><nav id="sidebar">
                <a href="/">New chat</a><a href="/notes">Notes</a></nav>
                <main id="chat-container"><textarea id="chat-input"></textarea></main>
                </div></body></html>""",
            )
            return
        if path == "/static/atlas/vendor/marked/marked.esm.js":
            route.fulfill(
                content_type="text/javascript",
                body=(
                    ROOT / "services/orchestrator/static/vendor/marked/marked.esm.js"
                ).read_text(),
            )
            return
        if path == "/project-mode/style.css":
            route.fulfill(
                content_type="text/css",
                body=(ROOT / "services/orchestrator/project_mode.css").read_text(),
            )
            return
        if path == f"/api/atlas/orgs/{ORG}/projects":
            if route.request.method == "POST":
                payload = route.request.post_data_json
                assert isinstance(payload, dict)
                value = dict(self.project_items[0], **payload)
                self.project_items.append(value)
                route.fulfill(json=value)
            else:
                route.fulfill(json={"items": self.project_items, "next_cursor": None})
            return
        if path == BASE + "/folders":
            route.fulfill(
                json={
                    "items": [
                        {
                            "id": VERSION,
                            "name": "Sources",
                            "locality": "server",
                            "model_use": "allow",
                            "revision": self.folder_revision,
                        }
                    ],
                    "next_cursor": None,
                }
            )
            return
        if path == BASE + "/repositories":
            if route.request.method == "POST":
                payload = route.request.post_data_json
                assert isinstance(payload, dict)
                self.calls.append((path, "POST", payload))
                self.repositories.append(
                    dict(
                        id=payload["approval_id"],
                        name="demo",
                        remote_ref=payload["remote_ref"],
                        branch="main",
                    )
                )
                self.file_items.append(
                    dict(
                        id=str(uuid4()),
                        version_id=str(uuid4()),
                        folder_id=payload["folder_id"],
                        relative_path="README.md",
                        locality="server",
                        index_status="ready",
                        availability="retained",
                        origin="import",
                    )
                )
                route.fulfill(json=self.repositories[-1])
            else:
                route.fulfill(json={"items": self.repositories, "next_cursor": None})
            return
        if path == BASE + "/repositories/import-approvals":
            payload = route.request.post_data_json
            assert isinstance(payload, dict)
            self.calls.append((path, "POST", payload))
            approval = dict(
                id=str(uuid4()),
                branch="main",
                paths=["README.md", "src/main.py"],
            )
            self.import_approvals.append(approval)
            route.fulfill(json=approval)
            return
        if path == BASE + "/repositories/connectors":
            route.fulfill(
                json={
                    "items": [
                        {
                            "id": VERSION,
                            "forge": "github",
                            "remote_ref": "https://forge.example/org/demo",
                            "repository": "org/demo",
                        }
                    ],
                    "next_cursor": None,
                }
            )
            return
        if path == BASE + "/files":
            if route.request.method == "POST":
                self.calls.append((path, "POST", None))
                message = BytesParser(policy=policy.default).parsebytes(
                    b"Content-Type: "
                    + route.request.headers["content-type"].encode()
                    + b"\r\n\r\n"
                    + (route.request.post_data_buffer or b"")
                )
                parts = {
                    part.get_param("name", header="content-disposition"): part
                    for part in message.iter_parts()
                }
                revision_bytes = parts["expected_parent_revision"].get_payload(
                    decode=True
                )
                assert isinstance(revision_bytes, bytes)
                revision = int(revision_bytes)
                self.assertEqual(revision, self.folder_revision)
                name_bytes = parts["path"].get_payload(decode=True)
                assert isinstance(name_bytes, bytes)
                name = name_bytes.decode()
                file = dict(
                    id=str(uuid4()),
                    version_id=str(uuid4()),
                    folder_id=VERSION,
                    relative_path=name,
                    locality="server",
                    index_status="ready",
                    availability="retained",
                )
                self.file_items.append(file)
                self.folder_revision += 1
                route.fulfill(json={"file": file, "job_id": str(uuid4())})
            else:
                route.fulfill(json={"items": self.file_items, "next_cursor": None})
            return
        if path == BASE:
            value = self.project_items[0]
            if route.request.method == "PATCH":
                payload = route.request.post_data_json
                assert isinstance(payload, dict)
                self.calls.append((path, "PATCH", payload))
                value.update(payload)
            route.fulfill(json=value)
            return
        if path == BASE + "/conversations" and route.request.method == "POST":
            self.calls.append((path, "POST", route.request.post_data_json))
            route.fulfill(json={"id": CONVERSATION})
            return
        if path in {BASE + "/memory", BASE + "/deliverables"}:
            route.fulfill(
                json={
                    "items": self.memory
                    if path.endswith("memory")
                    else self.deliverables,
                    "next_cursor": None,
                }
            )
            return
        self.fixture.turns = self.turns
        self.fixture.events = self.events
        self.fixture.approvals = self.approvals
        self.fixture.respond(route)
        self.turns = self.fixture.turns

    def open_projects(self) -> None:
        self.page.goto("http://127.0.0.1:18790/")
        self.page.locator("#atlas-project-entry").click()
        expect(self.page.locator("[data-project-card]")).to_have_count(4)

    def two_conversations(self, *hold: str) -> None:
        """Each conversation has its own turns and work sessions.

        A step named in ``hold`` ("conversation", "files", "session",
        "completion") reaches the server once and waits there until released.
        """
        self.hold = set(hold)
        self.held: dict[str, tuple[Route, dict[str, Any]]] = {}
        self.listed = [{"id": CONVERSATION, "title": "Greenhouse notes"}]
        self.turns_of: dict[str, list[dict[str, Any]]] = {
            CONVERSATION: [
                dict(
                    id=VERSION,
                    request_id=VERSION,
                    action="work",
                    state="completed",
                    content_refs=[
                        dict(kind="question", text="List the greenhouse seedlings"),
                        dict(kind="answer", text="Basil, chard and sorrel"),
                    ],
                )
            ],
            OPENED: [],
        }
        self.sessions: dict[str, dict[str, Any]] = {}
        self.context.route("**/*", self.exchange)

    def exchange(self, route: Route) -> None:
        path = urlsplit(route.request.url).path
        method = route.request.method
        body = route.request.post_data_json if method == "POST" else None
        if path == BASE + "/conversations":
            if method != "POST":
                route.fulfill(json={"items": self.listed, "next_cursor": None})
                return
            assert isinstance(body, dict)
            self.calls.append((path, method, body))
            self.listed.append({"id": OPENED, "title": body["title"]})
            self.answer("conversation", route, json={"id": OPENED})
        elif path.endswith("/turns"):
            turns = self.turns_of[path.split("/")[-2]]
            route.fulfill(json={"items": turns, "next_cursor": None})
        elif path == BASE + "/files" and method == "GET" and "files" in self.hold:
            self.answer(
                "files", route, json={"items": self.file_items, "next_cursor": None}
            )
        elif path == BASE + "/work-sessions" and method == "POST":
            assert isinstance(body, dict)
            self.calls.append((path, method, body))
            session = dict(
                id=str(uuid4()),
                conversation_id=body["conversation_id"],
                base_file_versions=body["base_versions"],
                state="ready",
                pending_approvals=[],
            )
            self.sessions[session["id"]] = session
            self.answer("session", route, json=session)
        elif path.split("/")[-1] in self.sessions:
            route.fulfill(json=self.sessions[path.split("/")[-1]])
        elif path == "/v1/chat/completions":
            assert isinstance(body, dict)
            self.calls.append((path, method, body))
            question = body["messages"][0]["content"]
            reply = "Answer to: " + question
            turn = dict(
                id=str(uuid4()),
                request_id=str(uuid4()),
                action="work",
                state="completed",
                content_refs=[
                    dict(kind="question", text=question),
                    dict(kind="answer", text=reply),
                ],
            )
            chunk = json.dumps({"choices": [{"delta": {"content": reply}}]})
            # The server lists the turn once it has taken the message.
            self.answer(
                "completion",
                route,
                content_type="text/event-stream",
                body=f"data: {chunk}\r\n\r\ndata: [DONE]\r\n\r\n",
                turn=(body["conversation_id"], turn),
            )
        else:
            self.respond(route)

    def answer(self, step: str, route: Route, **reply: Any) -> None:
        if step in self.hold:
            self.hold.discard(step)
            self.held[step] = (route, reply)
            self.waiting.append(route)
            return
        if "turn" in reply:
            conversation, turn = reply.pop("turn")
            self.turns_of[conversation].append(turn)
        route.fulfill(**reply)

    def wait_held(self, step: str) -> None:
        for _ in range(100):
            if step in self.held:
                return
            self.page.wait_for_timeout(50)
        self.fail(f"the {step} request never reached the server")

    def release(self, step: str) -> None:
        route, reply = self.held.pop(step)
        self.waiting.remove(route)
        self.answer(step, route, **reply)

    def completions(self, expected: int = 0) -> list[dict[str, Any]]:
        """The messages the server received, after waiting for ``expected`` of them."""
        for _ in range(100):
            found = [
                body for path, _, body in self.calls if path == "/v1/chat/completions"
            ]
            if len(found) >= expected:
                break
            self.page.wait_for_timeout(50)
        return found

    def unsent(self) -> Any:
        return self.page.evaluate(
            "key => JSON.parse(localStorage.getItem(key))", UNSENT
        )

    def say(self, text: str) -> None:
        self.page.get_by_role("textbox", name="Message", exact=True).fill(text)
        self.page.locator("[data-send]").click()

    def open_conversation(self, conversation: str) -> None:
        """From a conversation, back to the project and into another conversation."""
        if self.page.locator('[data-view="conversation"]').count():
            self.page.locator(".atlas-project-breadcrumb").nth(1).click()
        self.page.locator(f'[data-conversation="{conversation}"]').click()
        expect(self.page.locator('[data-view="conversation"]')).to_be_visible()

    def test_native_list_search_tabs_sort_and_project_overview(self) -> None:
        self.open_projects()
        self.assertTrue(self.page.locator("#sidebar #atlas-project-entry").is_visible())
        self.assertFalse(self.page.locator('#sidebar a[href="/notes"]').is_visible())
        expect(self.page.get_by_role("tab", name="Organisation")).to_have_count(0)
        self.page.get_by_role("tab", name="Partagé avec vous").click()
        expect(
            self.page.get_by_text("Aucun projet partagé pour le moment")
        ).to_be_visible()
        self.page.get_by_role("tab", name="Vos projets").click()
        self.page.get_by_role("button", name="Rechercher un projet", exact=True).click()
        self.page.get_by_role("searchbox").fill("budget")
        expect(self.page.locator("[data-project-card]")).to_have_count(1)
        self.page.get_by_role("searchbox").fill("")
        self.page.get_by_label("Trier les projets").select_option("name")
        expect(self.page.locator("[data-project-card]").first).to_contain_text(
            "Annual report"
        )
        self.page.locator(f'[data-project-card="{PROJECT}"]').click()
        expect(self.page.locator('[data-view="project"]')).to_be_visible()
        expect(self.page.locator(".atlas-project-conversations")).to_contain_text(
            "Document discussion"
        )
        expect(self.page.locator('[data-panel="instructions"]')).to_contain_text(
            "Instructions"
        )
        expect(self.page.locator('[data-panel="memory"]')).to_have_count(0)
        expect(self.page.locator("[data-action]")).to_have_count(0)
        self.assertNotIn("conversation=", self.page.url)
        self.assertFalse(self.page.locator("#sidebar").get_attribute("inert"))
        self.page.locator("[data-conversation]").click()
        expect(self.page.locator('[data-view="conversation"]')).to_be_visible()
        self.page.locator(".atlas-project-center").get_by_role(
            "button", name="Annual report", exact=True
        ).click()
        expect(self.page.locator('[data-view="project"]')).to_be_visible()

    def test_project_start_conversation_and_scope(self) -> None:
        self.open_project()
        self.page.get_by_role("textbox", name="Message", exact=True).fill(
            "Summarize the notes"
        )
        self.page.locator("[data-send]").click()
        expect(self.page.locator(".atlas-project-transcript")).to_contain_text(
            "Useful 59-site answer"
        )
        body = next(
            body for path, _, body in self.calls if path == "/v1/chat/completions"
        )
        from services.retrieval.project_work_contract import validate

        validate("ProjectChatRequest", body)
        self.assertEqual(body["project_id"], PROJECT)
        self.assertEqual(body["org_id"], ORG)
        self.assertEqual(body["conversation_id"], CONVERSATION)
        self.assertEqual(body["file_version_ids"], [VERSION])
        self.assertEqual(
            len(
                [
                    p
                    for p, method, _ in self.calls
                    if p == BASE + "/conversations" and method == "POST"
                ]
            ),
            1,
        )

    def test_rename_with_revision_and_no_html_injection(self) -> None:
        self.project_items[0]["name"] = '<img src=x onerror="alert(1)">'
        self.open_projects()
        expect(self.page.locator(".atlas-project-card img")).to_have_count(0)
        self.page.locator(f'[data-project-card="{PROJECT}"]').click()
        self.page.get_by_role("button", name="Renommer le projet").click()
        self.page.get_by_role("textbox", name="Nom", exact=True).fill("Revised report")
        self.page.get_by_role("button", name="Enregistrer", exact=True).click()
        expect(self.page.get_by_role("heading", name="Revised report")).to_be_visible()

    def test_owner_can_archive_from_card_and_find_it_in_archived_filter(self) -> None:
        self.open_projects()
        card = self.page.locator(f'[data-project-card="{PROJECT}"]')
        card.get_by_role("button", name="Archiver", exact=True).click()
        self.page.locator("dialog[open] [data-confirm]").click()
        expect(self.page.locator("[data-project-card]")).to_have_count(3)
        self.page.get_by_role("tab", name="Archivés", exact=True).click()
        expect(self.page.locator(f'[data-project-card="{PROJECT}"]')).to_have_count(1)
        self.assertIn((BASE, "PATCH", {"state": "archived"}), self.calls)

    def test_file_cards_scoped_download_and_preview(self) -> None:
        self.deliverables = [
            dict(
                id=VERSION,
                file_version_id=VERSION,
                filename="Report.docx",
                download_route=BASE + "/deliverables/" + VERSION + "/download",
                request_id=SESSION,
            )
        ]
        self.turns = [
            dict(
                id=VERSION,
                request_id=SESSION,
                action="work",
                state="completed",
                content_refs=[dict(kind="answer", text="Your document is ready.")],
            )
        ]
        self.mount()
        card = self.page.locator(".atlas-project-transcript [data-deliverable]")
        expect(card).to_be_visible()
        download = card.get_by_role("link", name="Télécharger").get_attribute("href")
        assert download is not None
        self.assertTrue(download.endswith("/download"))
        card.get_by_role("button", name="Aperçu").click()
        self.page.wait_for_function("Boolean(window.preview)")
        self.assertEqual(self.page.evaluate("window.preview.kind"), "markdown")

    def test_mobile_grid_and_theme_and_locale_completeness(self) -> None:
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.open_projects()
        cards = self.page.locator("[data-project-card]")
        first, second = cards.nth(0).bounding_box(), cards.nth(1).bounding_box()
        assert first is not None and second is not None
        self.assertEqual(first["x"], second["x"])
        self.assertGreater(second["y"], first["y"])
        self.page.locator(f'[data-project-card="{PROJECT}"]').click()
        expect(self.page.locator('[data-view="project"]')).to_be_visible()
        right, center = (
            self.page.locator(".atlas-project-right").bounding_box(),
            self.page.locator(".atlas-project-center").bounding_box(),
        )
        assert right is not None and center is not None
        self.assertGreaterEqual(right["y"], center["y"] + center["height"] - 1)
        self.page.evaluate("document.documentElement.className='dark'")
        self.assertEqual(
            self.page.locator("#atlas-project").evaluate(
                "n => getComputedStyle(n).backgroundColor"
            ),
            "rgb(36, 36, 34)",
        )
        self.assertTrue(
            self.page.evaluate(
                "Object.values(atlasProjectLocale.rows).every(row => row.length === atlasProjectLocale.keys.length && row.every(Boolean))"
            )
        )
        self.assertLessEqual(
            self.page.evaluate("document.documentElement.scrollWidth"), 390
        )

    def test_approval_decision_and_expiry_are_preserved(self) -> None:
        self.approvals = [
            dict(
                id=VERSION,
                action_kind="delete",
                paths=["Notes.md"],
                destination={"kind": "server"},
                maximum_bytes=40,
                expires_at="2099-01-01T00:00:00Z",
                decision="pending",
                action_digest="a" * 64,
            )
        ]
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
                conversation_id=CONVERSATION,
                request_id=SESSION,
                version=1,
                seq=1,
                type="approval",
                status="awaiting_approval",
                output={"approval": self.approvals[0]},
            )
        ]
        self.mount("&session=" + SESSION)
        card = self.page.locator("[data-approval]")
        card.get_by_role("button", name="Refuser", exact=True).click()
        expect(card.get_by_role("button", name="Refuser", exact=True)).to_be_disabled()
        decisions = [
            body
            for path, method, body in self.calls
            if path.endswith("/decision") and method == "POST"
        ]
        self.assertEqual(decisions, [{"allow": False, "action_digest": "a" * 64}])
        self.approvals[0]["expires_at"] = "2000-01-01T00:00:00Z"
        self.page.reload()
        # An expired request is shown expired, without buttons to press.
        expired = self.page.locator("[data-approval]")
        expect(expired).to_have_attribute("data-decision", "expired")
        expect(expired.get_by_role("button")).to_have_count(0)

    def test_instructions_and_removals_are_done_at_once_without_a_model(self) -> None:
        writes: list[tuple[str, str, str | None, object]] = []
        text = {"value": "Keep originals"}

        def instructions(route: Route) -> None:
            request = route.request
            if request.method == "PUT":
                body = request.post_data_json
                assert isinstance(body, dict)
                writes.append(
                    ("PUT", "instructions", request.headers.get("if-match"), body)
                )
                text["value"] = body["text"]
            route.fulfill(json={"version": VERSION, "text": text["value"]})

        def item(route: Route) -> None:
            request = route.request
            kind, identifier = urlsplit(request.url).path.split("/")[-2:]
            if request.method == "DELETE":
                writes.append(
                    ("DELETE", kind, request.headers.get("if-match"), identifier)
                )
                items = self.file_items if kind == "files" else self.memory
                items[:] = [value for value in items if value["id"] != identifier]
                route.fulfill(status=202, json={"job_id": VERSION})
            else:
                route.fulfill(json={"id": identifier, "revision": 4})

        self.project_items[0]["instructions_file_id"] = SESSION
        self.file_items[0].update(revision=2)
        self.memory.append({"id": CONVERSATION, "text": "Dawn", "revision": 3})
        self.context.route("**" + BASE + "/instructions", instructions)
        self.context.route("**" + BASE + "/files/*", item)
        self.context.route("**" + BASE + "/memory/*", item)
        self.open_project()
        panel = self.page.locator('[data-panel="instructions"]')
        panel.get_by_role("textbox").fill("Use concise language.")
        panel.get_by_role("button", name="Enregistrer", exact=True).click()
        expect(self.page.locator(".atlas-project-notice")).to_have_text("Enregistré")
        expect(panel.get_by_role("textbox")).to_have_value("Use concise language.")
        expect(panel.get_by_role("button")).to_be_hidden()
        for name, count in (("files", len(self.file_items)), ("memory", 1)):
            rows = self.page.locator(f'[data-panel="{name}"] [data-remove]')
            expect(rows).to_have_count(count)
            rows.first.click(force=True)
            dialog = self.page.locator("dialog[open]")
            dialog.get_by_role("button", name="Annuler", exact=True).click()
            expect(rows).to_have_count(count)
            rows.first.click(force=True)
            dialog.get_by_role("button", name="Retirer", exact=True).click()
            expect(rows).to_have_count(count - 1)
        self.assertEqual(
            [write[:3] for write in writes],
            [
                ("PUT", "instructions", '"4"'),
                ("DELETE", "files", '"2"'),
                ("DELETE", "memory", '"3"'),
            ],
        )
        self.assertEqual(
            writes[0][3], {"text": "Use concise language.", "base_version": VERSION}
        )
        self.assertFalse(
            any(path == "/v1/chat/completions" for path, _, _ in self.calls)
        )

    def test_all_locales_and_explicit_choice_override_browser(self) -> None:
        for language, label in [
            ("fr", "Vos projets"),
            ("en", "Your projects"),
            ("de", "Ihre Projekte"),
            ("es", "Tus proyectos"),
            ("it", "I tuoi progetti"),
        ]:
            self.context.add_init_script(
                "localStorage.setItem('locale','" + language + "');"
            )
            self.open_projects()
            expect(self.page.get_by_role("tab", name=label, exact=True)).to_be_visible()

    def test_session_scope_mismatch_fails_closed(self) -> None:
        self.context.route(
            "**/work-sessions/" + SESSION,
            lambda route: route.fulfill(
                json={
                    "id": SESSION,
                    "conversation_id": VERSION,
                    "base_file_versions": [],
                    "pending_approvals": [],
                    "state": "ready",
                }
            ),
        )
        self.page.goto(
            f"http://127.0.0.1:18790/project-mode?org={ORG}&project={PROJECT}&conversation={CONVERSATION}&session={SESSION}"
        )
        expect(self.page.locator("#atlas-project-failure")).to_be_visible()
        expect(self.page.locator("[data-send]")).to_have_count(0)
        self.assertFalse(
            any(path == "/v1/chat/completions" for path, _, _ in self.calls)
        )

    def test_remote_targets_are_only_in_admin_settings(self) -> None:
        self.open_projects()
        expect(
            self.page.get_by_role("button", name="Cibles distantes", exact=True)
        ).to_have_count(0)
        self.context.route(
            "**/api/atlas/me",
            lambda route: route.fulfill(
                json={
                    "memberships": [
                        {"org_id": ORG, "role": "admin", "name": "Test organization"}
                    ]
                }
            ),
        )
        self.page.goto("http://127.0.0.1:18790/admin/settings")
        self.page.get_by_role("button", name="Cibles distantes", exact=True).click()
        expect(
            self.page.get_by_role("heading", name="Exécution à distance", exact=True)
        ).to_be_visible()

    def test_owner_links_repository_and_imports_files(self) -> None:
        self.project_items[0]["role"] = "owner"
        self.open_project()
        self.page.get_by_role("button", name="Dépôt", exact=True).click()
        modal = self.page.get_by_role("dialog")
        expect(modal.get_by_role("heading", name="Dépôt", exact=True)).to_be_visible()
        modal.get_by_role("combobox", name="Connecteur", exact=True).select_option(
            VERSION
        )
        modal.get_by_role("combobox", name="Dossier", exact=True).select_option(VERSION)
        modal.get_by_role("button", name="Approuver l’importation").click()
        card = modal.locator("[data-import-approval]")
        expect(card).to_contain_text("Approbation d’importation")
        expect(card).to_contain_text("Branche: main")
        expect(card).to_contain_text("Fichiers: 2")
        card.get_by_role("button", name="Accepter", exact=True).click()
        expect(modal).to_have_count(0)
        expect(self.page.locator("[data-panel='files']")).to_contain_text("README.md")
        expect(self.page.locator("[data-panel='files']")).to_contain_text(
            "Source: import"
        )
        self.assertEqual(
            [
                body
                for path, _, body in self.calls
                if path == BASE + "/repositories/import-approvals"
            ],
            [
                dict(
                    connector_id=VERSION,
                    folder_id=VERSION,
                    remote_ref="https://forge.example/org/demo",
                )
            ],
        )
        create = [
            body
            for path, method, body in self.calls
            if path == BASE + "/repositories" and method == "POST"
        ]
        self.assertEqual(len(create), 1)
        self.assertEqual(create[0]["approval_id"], self.import_approvals[0]["id"])

    def test_repository_panel_is_hidden_without_editor_role(self) -> None:
        self.project_items[0]["role"] = "viewer"
        self.open_projects()
        self.page.locator(f'[data-project-card="{PROJECT}"]').click()
        expect(self.page.get_by_role("button", name="Dépôt", exact=True)).to_have_count(
            0
        )

    def test_repository_error_is_localized(self) -> None:
        self.project_items[0]["role"] = "owner"
        self.context.route(
            "**" + BASE + "/repositories/import-approvals",
            lambda route: route.fulfill(status=403, json={"error": "forbidden"}),
        )
        self.open_projects()
        self.page.locator(f'[data-project-card="{PROJECT}"]').click()
        self.page.get_by_role("button", name="Dépôt", exact=True).click()
        modal = self.page.get_by_role("dialog")
        modal.get_by_role("combobox", name="Connecteur", exact=True).select_option(
            VERSION
        )
        modal.get_by_role("button", name="Approuver l’importation").click()
        expect(modal.get_by_role("status")).to_have_text("Connecteur non autorisé")

    def test_pending_approval_restored_from_conversation_events(self) -> None:
        self.approvals = [
            dict(
                id=VERSION,
                action_kind="delete",
                paths=["Notes.md"],
                destination={"kind": "server"},
                maximum_bytes=40,
                expires_at="2099-01-01T00:00:00Z",
                decision="pending",
                action_digest="a" * 64,
            )
        ]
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
                conversation_id=CONVERSATION,
                session_id=SESSION,
                request_id=SESSION,
                version=1,
                seq=1,
                type="approval",
                status="awaiting_approval",
                output={"approval": self.approvals[0]},
            )
        ]
        self.mount()
        expect(
            self.page.locator("[data-approval]").get_by_role(
                "button", name="Accepter", exact=True
            )
        ).to_be_enabled()
        self.assertIn("session=" + SESSION, self.page.url)

    def test_document_preview_is_read_only_and_localized(self) -> None:
        self.context.route(
            "**/preview",
            lambda route: route.fulfill(
                content_type="text/html; charset=utf-8",
                body='<html><body><div style="display:contents"></div><script src="/preview-client.js"></script></body></html>',
            ),
        )
        self.context.route(
            "**/preview-client.js",
            lambda route: route.fulfill(
                content_type="text/javascript; charset=utf-8",
                # Clear the base fixture's explicit English setting after all
                # init scripts, before the real preview creates its controls.
                body="localStorage.removeItem('locale');delete window.atlasSideView;"
                + (ROOT / "services/orchestrator/chat-ui.js").read_text(),
            ),
        )
        self.context.route(
            "**/static/atlas/vendor/marked/marked.esm.js",
            lambda route: route.fulfill(
                content_type="text/javascript",
                body=(
                    ROOT / "services/orchestrator/static/vendor/marked/marked.esm.js"
                ).read_text(),
            ),
        )
        self.page.goto("http://127.0.0.1:18790/preview")
        self.page.wait_for_function("Boolean(window.atlasSideView)")
        self.page.evaluate(
            "atlasSideView.open({kind:'markdown',content:'# Annual report\\n\\nReview the budget.',title:'Report.docx',readOnly:true})"
        )
        expect(self.page.locator(".atlas-side-preview")).to_contain_text(
            "Annual report"
        )
        expect(self.page.locator(".atlas-side-editor")).to_be_hidden()
        expect(
            self.page.get_by_role("button", name="Modifier", exact=True)
        ).to_have_count(0)
        self.page.get_by_role(
            "button", name="Fermer la vue latérale", exact=True
        ).click()
        expect(self.page.locator("#atlas-side-view")).to_be_hidden()

    def test_next_turn_refreshes_changed_file_snapshot(self) -> None:
        self.mount()
        message = self.page.get_by_role("textbox", name="Message", exact=True)
        message.fill("Summarize the source")
        self.page.locator("[data-send]").click()
        expect(self.page.locator(".atlas-project-transcript")).to_contain_text(
            "Useful 59-site answer"
        )
        expect(self.page.locator("[data-send]")).to_be_enabled()
        updated = "50000000-0000-4000-8000-000000000002"
        self.context.route(
            "**" + BASE + "/files",
            lambda route: route.fulfill(
                json={
                    "items": [
                        {
                            "id": VERSION,
                            "version_id": updated,
                            "folder_id": VERSION,
                            "relative_path": "Notes.md",
                            "locality": "server",
                            "availability": "retained",
                            "index_status": "ready",
                        }
                    ],
                    "next_cursor": None,
                }
            ),
        )
        # Reopening uses the saved session but must acquire the changed source version.
        self.page.reload()
        self.page.locator("[data-send]:not([disabled])").wait_for()
        self.page.get_by_role("textbox", name="Message", exact=True).fill(
            "Review the updated source"
        )
        self.page.locator("[data-send]").click()
        expect(self.page.locator("[data-send]")).to_be_enabled()
        calls = [
            body
            for path, method, body in self.calls
            if path == "/v1/chat/completions" and method == "POST"
        ]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[-1]["file_version_ids"], [updated])
        sessions = [
            body
            for path, method, body in self.calls
            if path == BASE + "/work-sessions" and method == "POST"
        ]
        self.assertEqual(
            sessions[-1]["base_versions"], [{"file_id": VERSION, "version_id": updated}]
        )

    def test_answer_markdown_is_readable_and_scoped(self) -> None:
        self.turns = [
            dict(
                id=VERSION,
                request_id=SESSION,
                action="chat",
                state="completed",
                content_refs=[
                    dict(
                        kind="answer",
                        text="## Review\n\n- First item\n- Second item\n\n**Total**: 42\n\n[Untrusted](https://example.invalid/)\n\n<img src=x onerror=alert(1)><script>alert(1)</script>",
                    )
                ],
            )
        ]
        self.mount()
        answer = self.page.locator('.answer[data-format="markdown"]')
        expect(answer.get_by_role("heading", name="Review", exact=True)).to_be_visible()
        expect(answer.locator("li")).to_have_count(2)
        expect(answer.locator("strong")).to_have_text("Total")
        expect(answer.locator("img,script,a")).to_have_count(0)

    def test_drop_two_files_without_starting_a_model_turn(self) -> None:
        self.open_projects()
        self.page.locator(f'[data-project-card="{PROJECT}"]').click()
        drop = self.page.locator(".atlas-project-drop")
        drop.wait_for()
        transfer = self.page.evaluate_handle(
            "() => {const data=new DataTransfer(); data.items.add(new File(['# Brief'],'Brief.md',{type:'text/markdown'})); data.items.add(new File(['Budget: 12000'],'Budget.txt',{type:'text/plain'})); return data;}"
        )
        drop.dispatch_event("drop", {"dataTransfer": transfer})
        expect(self.page.locator('[data-panel="files"]')).to_contain_text("Brief.md")
        expect(self.page.locator('[data-panel="files"]')).to_contain_text("Budget.txt")
        expect(self.page.locator("[data-send]")).to_be_enabled()
        self.assertEqual(self.folder_revision, 2)
        self.assertFalse(
            any(path == "/v1/chat/completions" for path, _, _ in self.calls)
        )

    def test_first_message_goes_out_when_the_person_leaves_during_creation(
        self,
    ) -> None:
        question = "Plan the orchard open day"
        self.two_conversations("conversation")
        self.page.goto(
            f"http://127.0.0.1:18790/project-mode?org={ORG}&project={PROJECT}"
        )
        self.page.locator("[data-send]:not([disabled])").wait_for()
        self.say(question)
        self.wait_held("conversation")
        # The person opens another conversation before the new one exists.
        self.open_conversation(CONVERSATION)
        transcript = self.page.locator(".atlas-project-transcript")
        expect(transcript).to_contain_text("Basil, chard and sorrel")
        self.release("conversation")
        sent = self.completions(1)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["conversation_id"], OPENED)
        self.assertEqual(sent[0]["messages"], [{"role": "user", "content": question}])
        # The conversation being read shows nothing of the other one's message.
        self.page.wait_for_function("key => !localStorage.getItem(key)", arg=UNSENT)
        self.page.wait_for_timeout(1700)
        self.assertEqual(len(self.completions()), 1)
        self.assertIn("conversation=" + CONVERSATION, self.page.url)
        expect(transcript).not_to_contain_text("orchard")
        expect(self.page.locator("[data-running]")).to_have_count(0)
        message = self.page.get_by_role("textbox", name="Message", exact=True)
        expect(message).to_have_value("")
        expect(self.page.locator("[data-send]")).to_be_enabled()
        # Coming back to the first conversation shows its turn.
        self.open_conversation(OPENED)
        expect(transcript).to_contain_text(question)
        expect(transcript).to_contain_text("Answer to: " + question)
        expect(message).to_have_value("")

    def test_first_message_goes_out_when_the_person_leaves_before_its_session(
        self,
    ) -> None:
        question = "Draft the ferry timetable notice"
        self.two_conversations("session", "completion")
        self.page.goto(
            f"http://127.0.0.1:18790/project-mode?org={ORG}&project={PROJECT}"
        )
        self.page.locator("[data-send]:not([disabled])").wait_for()
        self.say(question)
        self.wait_held("session")
        self.assertIn("conversation=" + OPENED, self.page.url)
        self.open_conversation(CONVERSATION)
        transcript = self.page.locator(".atlas-project-transcript")
        expect(transcript).to_contain_text("Basil, chard and sorrel")
        self.release("session")
        self.wait_held("completion")
        sent = self.completions(1)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["conversation_id"], OPENED)
        self.assertEqual(sent[0]["messages"][0]["content"], question)
        self.assertEqual(
            self.sessions[sent[0]["work_session_id"]]["conversation_id"], OPENED
        )
        expect(transcript).not_to_contain_text("ferry")
        expect(self.page.locator("[data-running]")).to_have_count(0)
        # Coming back while the message is on its way shows it running, with Stop.
        self.open_conversation(OPENED)
        expect(self.page.locator("[data-running]")).to_be_visible()
        expect(transcript).to_contain_text(question)
        expect(self.page.locator("[data-stop]")).to_be_visible()
        expect(self.page.locator("[data-send]")).to_be_disabled()
        self.release("completion")
        expect(transcript).to_contain_text("Answer to: " + question)
        expect(self.page.locator("[data-send]")).to_be_enabled()
        self.assertEqual(len(self.completions()), 1)
        self.assertIsNone(self.unsent())

    def test_message_in_a_conversation_goes_out_when_the_person_leaves(self) -> None:
        question = "Compare the two kiln schedules"
        self.two_conversations()
        self.mount()
        self.hold.add("files")
        self.say(question)
        self.wait_held("files")
        self.page.locator(".atlas-project-breadcrumb").nth(1).click()
        expect(self.page.locator('[data-view="project"]')).to_be_visible()
        self.release("files")
        sent = self.completions(1)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["conversation_id"], CONVERSATION)
        self.assertEqual(sent[0]["messages"][0]["content"], question)
        self.assertEqual(sent[0]["file_version_ids"], [VERSION])
        self.page.wait_for_function("key => !localStorage.getItem(key)", arg=UNSENT)
        expect(self.page.locator("[data-running]")).to_have_count(0)
        self.open_conversation(CONVERSATION)
        transcript = self.page.locator(".atlas-project-transcript")
        expect(transcript).to_contain_text("Answer to: " + question)
        self.assertEqual(len(self.completions()), 1)

    def test_stop_still_cancels_a_message(self) -> None:
        question = "Outline the lighthouse tour"
        self.two_conversations("session")
        self.mount()
        message = self.page.get_by_role("textbox", name="Message", exact=True)
        self.say(question)
        self.wait_held("session")
        self.page.locator("[data-stop]").click()
        # Stopped before it left: nothing is sent, and the text is back, unmarked.
        expect(self.page.locator("[data-send]")).to_be_enabled()
        expect(message).to_have_value(question)
        expect(self.page.locator("[data-unsent]")).to_be_hidden()
        expect(self.page.locator("[data-running]")).to_have_count(0)
        self.page.wait_for_timeout(500)
        self.assertEqual(self.completions(), [])
        self.assertIsNone(self.unsent())
        # Stopped on its way to the server: the request is dropped.
        self.hold.add("completion")
        failed: list[str] = []
        self.page.on("requestfailed", lambda request: failed.append(request.url))
        self.page.locator("[data-send]").click()
        self.wait_held("completion")
        self.page.locator("[data-stop]").click()
        expect(self.page.locator("[data-send]")).to_be_enabled()
        expect(self.page.locator("[data-running]")).to_have_count(0)
        self.assertTrue(any(url.endswith("/v1/chat/completions") for url in failed))
        self.assertIsNone(self.unsent())

    def test_unsent_message_returns_after_a_reload_until_sent_or_discarded(
        self,
    ) -> None:
        question = "Summarize the apiary inspection"
        self.two_conversations("completion")
        self.mount()
        message = self.page.get_by_role("textbox", name="Message", exact=True)
        notice = self.page.locator("[data-unsent]")
        self.say(question)
        self.wait_held("completion")
        self.assertEqual([item["text"] for item in self.unsent()], [question])
        # The page is reloaded before the server has accepted the message.
        self.page.reload()
        del self.held["completion"]
        self.page.locator("[data-send]:not([disabled])").wait_for()
        expect(message).to_have_value(question)
        expect(notice).to_contain_text("Ce message n’a pas été envoyé.")
        # Nothing is sent again without the person.
        self.page.wait_for_timeout(1700)
        self.assertEqual(len(self.completions()), 1)
        self.page.locator("[data-send]").click()
        transcript = self.page.locator(".atlas-project-transcript")
        expect(transcript).to_contain_text("Answer to: " + question)
        expect(self.page.locator("[data-send]")).to_be_enabled()
        expect(notice).to_be_hidden()
        expect(message).to_have_value("")
        self.assertEqual(len(self.completions()), 2)
        self.assertIsNone(self.unsent())
        self.page.reload()
        self.page.locator("[data-send]:not([disabled])").wait_for()
        expect(message).to_have_value("")
        # A second unsent message is discarded by the person.
        self.hold.add("completion")
        self.say("Rename the apiary rows")
        self.wait_held("completion")
        self.page.reload()
        self.page.locator("[data-send]:not([disabled])").wait_for()
        expect(message).to_have_value("Rename the apiary rows")
        notice.get_by_role("button", name="Effacer", exact=True).click()
        expect(message).to_have_value("")
        expect(notice).to_be_hidden()
        self.assertIsNone(self.unsent())

    def test_refused_message_is_given_back_as_not_sent(self) -> None:
        question = "Schedule the tide pool survey"
        self.two_conversations()
        self.context.route(
            "**/v1/chat/completions",
            lambda route: route.fulfill(status=503, json={"error": "provider_error"}),
        )
        self.mount()
        self.say(question)
        notice = self.page.locator("[data-unsent]")
        expect(notice).to_be_visible()
        message = self.page.get_by_role("textbox", name="Message", exact=True)
        expect(message).to_have_value(question)
        expect(self.page.locator("[data-send]")).to_be_enabled()
        self.assertEqual([item["text"] for item in self.unsent()], [question])
