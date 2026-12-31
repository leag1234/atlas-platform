"""Text project deliverables (MD, CSV, TXT, HTML): validation, tools and headers."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import PurePosixPath
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from packages.text_deliverables import (
    TEXT_MIMES,
    TextDeliverableError,
    irregular_table,
    plain_text,
    stored_text,
    validate_text,
    visible_text,
)
from services.retrieval.project_identity import ProjectError


class TextValidationTests(unittest.TestCase):
    def test_valid_text_formats(self) -> None:
        for suffix, raw in (
            (".md", "# Résumé\n\n- point\n".encode()),
            (".csv", b'name,note\r\n"Doe, Jane","said ""yes"""\r\n\r\n'),
            (".txt", "Plain text été\n".encode()),
            (".html", b"<!doctype html><p>Body</p><script>x()</script>"),
        ):
            with self.subTest(suffix=suffix):
                self.assertEqual(validate_text(raw, suffix), raw.decode())

    def test_named_failures(self) -> None:
        for suffix, raw, code in (
            (".csv", b"a,b\n1,2,3\n", "csv_inconsistent_columns"),
            (".csv", b'a,b\n"1,2\n', "csv_parse_error"),
            (".csv", b"\n\n", "text_empty"),
            (".md", "café".encode("latin-1"), "text_not_utf8"),
            (".html", b"\xff\xfe<p>x</p>", "text_not_utf8"),
            (".txt", b" \n\t\n", "text_empty"),
            (".txt", b"", "text_empty"),
            (".json", b"{}", "unsupported_text_format"),
        ):
            with self.subTest(suffix=suffix, code=code):
                with self.assertRaises(TextDeliverableError) as caught:
                    validate_text(raw, suffix)
                self.assertEqual(caught.exception.code, code)

    def test_text_is_known_by_its_content(self) -> None:
        for raw in (b"all:\n\ttrue\r\n", "été".encode(), b"\x1b[1mok", b""):
            self.assertTrue(plain_text(raw))
        for raw in (b"\x00\x01", b"\x7fELF\x02", b"\xff\xfe", b"a\x00b"):
            self.assertFalse(plain_text(raw))

    def test_a_table_that_is_not_regular_is_kept_and_read_as_it_is(self) -> None:
        for raw, code in (
            (b"a,b\n1,2,3\n", "csv_inconsistent_columns"),
            (b'a,b\n"1,2\n', "csv_parse_error"),
        ):
            self.assertEqual(stored_text(raw, ".csv"), raw.decode())
            self.assertEqual(visible_text(raw.decode(), ".csv"), raw.decode())
            found = irregular_table(raw, ".csv")
            assert found is not None
            self.assertEqual(found.code, code)
            self.assertIsNone(irregular_table(raw, ".txt"))
        self.assertIsNone(irregular_table(b"a,b\n1,2\n", ".csv"))
        self.assertIsNone(irregular_table(b"\xff", ".csv"))

    def test_visible_text_for_source_coverage(self) -> None:
        self.assertEqual(
            visible_text("<p>Fish &amp; chips</p>", ".html"), "Fish & chips"
        )
        self.assertEqual(visible_text('a,"b ""c"""\n', ".csv"), 'a\nb "c"')
        self.assertEqual(visible_text("# T", ".md"), "# T")


class RetrievalReopenTests(unittest.TestCase):
    def test_a_text_preview_names_its_encoding(self) -> None:
        from types import SimpleNamespace

        from services.retrieval.project_files import ProjectFiles

        raw = 'VOWELS = set("aeiouéèà")\n'.encode()
        derived = {
            "id": "d1",
            "source_version_id": "v1",
            "size_bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "mime": "text/plain",
        }
        rows: dict[str, Any] = {
            "version": {"file_id": "f1"},
            "file": {"relative_path": "count.py"},
            "derived": derived,
        }
        private: dict[str, Any] = {
            "deliverable": {"preview_id": "d1"},
            "derived": {"content": base64.b64encode(raw).decode()},
        }
        files = SimpleNamespace(
            deliverable=lambda _: {"file_version_id": "v1"},
            get=lambda kind, _: rows[kind],
            rendered_preview=lambda _: None,
            row=lambda kind, _: {"private": private[kind]},
        )
        status, body, headers = ProjectFiles.preview(files, "x")  # type: ignore[arg-type]
        self.assertEqual((status, body), (200, raw))
        self.assertEqual(headers["Content-Type"], "text/plain; charset=utf-8")

    def test_reopen_returns_text_bytes_and_names_failures(self) -> None:
        from services.retrieval.project_files import PUBLICATION_MIMES, reopen_artifact

        self.assertEqual(
            {k: PUBLICATION_MIMES[k] for k in TEXT_MIMES},
            {
                ".md": "text/markdown",
                ".csv": "text/csv",
                ".txt": "text/plain",
                ".html": "text/html",
                ".svg": "image/svg+xml",
            },
        )
        self.assertEqual(reopen_artifact(b"a,b\n1,2\n", ".csv"), b"a,b\n1,2\n")
        for raw, suffix, code in (
            (b"\xc3(", ".txt", "text_not_utf8"),
            (b"a,b\n\xc3(\n", ".csv", "text_not_utf8"),
            (b"<g>", ".svg", "svg_not_well_formed"),
            (b"   ", ".md", "text_empty"),
        ):
            with self.assertRaises(ProjectError) as caught:
                reopen_artifact(raw, suffix)
            self.assertEqual(caught.exception.status, 422)
            self.assertIn(code, str(caught.exception.body["message"]))


class WorkToolTests(unittest.TestCase):
    def test_text_document_preview_sources_and_failures(self) -> None:
        """The text sent is the file: the person's notes declared as sources
        are never appended as a Sources section, and a CSV or HTML file is not
        refused for leaving them out (staging -151)."""
        from services.orchestrator.project_document_tools import text_document

        document = text_document("# Notes\n\nOwn text\n", ".md")
        self.assertEqual(document.content, document.preview)
        self.assertEqual(hashlib.sha256(document.content).hexdigest(), document.sha256)
        self.assertEqual(document.content, b"# Notes\n\nOwn text\n")
        # A table the workspace holds is published as it is.
        held = text_document("a,b\n1\n", ".csv", written=False)
        self.assertEqual(held.content, b"a,b\n1\n")
        plain = text_document("Own text", ".txt")
        self.assertEqual(plain.content, b"Own text")
        table = text_document("item\nOther\n", ".csv")
        self.assertEqual(table.content, b"item\nOther\n")
        html = text_document("<p>First &amp; evidence</p>", ".html")
        self.assertEqual(html.content, b"<p>First &amp; evidence</p>")
        for text, suffix, code in (
            ("a,b\n1\n", ".csv", "csv_inconsistent_columns"),
            ("   ", ".txt", "text_empty"),
            ("bad \ud800", ".md", "text_not_utf8"),
            ("x" * 1048577, ".txt", "text_size_limit"),
        ):
            with self.subTest(suffix=suffix, code=code):
                with self.assertRaisesRegex(ValueError, code):
                    text_document(text, suffix)

    def test_execute_routes_text_paths_without_office_rendering(self) -> None:
        from services.orchestrator import project_document_tools as tools_module

        captured: list[dict[str, Any]] = []

        async def publish(tools: Any, args: dict[str, Any], timeout: float) -> Any:
            captured.append(args)
            return dict(ok=True)

        tools = AsyncMock()
        with patch.object(tools_module, "publish", side_effect=publish):
            for path in ("notes.md", "table.CSV", "log.txt", "page.html"):
                reply = asyncio.run(
                    tools_module.execute(
                        tools,
                        "publish_document",
                        json.dumps(
                            dict(
                                path=path, title="Ignored", content="a,b\n", sources=[]
                            )
                        ),
                        30,
                    )
                )
                self.assertEqual(reply, dict(ok=True))
            self.assertEqual([a["content"] for a in captured], ["a,b\n"] * 4)
            for bad in (
                dict(path="notes.md", content="x", sources=[], slides=[]),
                dict(path="notes.md", content="x", sources=[], formulas=True),
                dict(path="notes.md", content="", sources=[]),
                dict(path="notes.md", content=dict(title="T", sections=[]), sources=[]),
            ):
                with self.assertRaises(ValueError):
                    asyncio.run(
                        tools_module.execute(
                            tools, "publish_document", json.dumps(bad), 30
                        )
                    )
        self.assertEqual(len(captured), 4)

    def test_a_workspace_path_names_the_file_of_the_project(self) -> None:
        """The workspace holds a file under its folder's identifier: published
        under that path, a corrected file became a second one."""
        from services.orchestrator.project_document_tools import named_in_project

        delivered, own, unknown = (str(uuid4()) for _ in range(3))
        execution = AsyncMock()
        execution.broker.public.return_value = (
            200,
            {"items": [{"id": delivered}, {"id": own}]},
        )

        def named(path: str) -> str:
            return str(
                asyncio.run(
                    named_in_project(execution, PurePosixPath(path), {"id": delivered})
                )
            )

        self.assertEqual(named(f"{delivered}/garden/plan.html"), "garden/plan.html")
        for path in ("plan.html", "garden/plan.html"):
            self.assertEqual(named(path), path)
        execution.broker.public.assert_not_called()
        # A folder of the person's own: the file is saved in its place.
        with self.assertRaisesRegex(ValueError, "saved in its place"):
            named(f"{own}/plan.html")
        self.assertEqual(named(f"{unknown}/plan.html"), f"{unknown}/plan.html")

    def test_declaration_names_text_formats_and_office_stays_unchanged(self) -> None:
        from services.orchestrator.project_document_tools import (
            DESCRIPTIONS,
            ModelPublish,
            text_output,
        )

        description = DESCRIPTIONS["publish_document"]
        self.assertIn("DOCX, XLSX, PPTX, PDF, MD, CSV, TXT or HTML", description)
        self.assertIn("For PPTX send title and slides", description)
        self.assertEqual(ModelPublish.model_json_schema()["title"], "ModelPublish")
        self.assertTrue(text_output(dict(path="a/b.HTML")))
        for path in ("a.docx", "a.xlsx", "a.pptx", "a.pdf", "a.htm", "a"):
            self.assertFalse(text_output(dict(path=path)))

    def test_markdown_and_text_requests_select_documents_group(self) -> None:
        from services.orchestrator.work_tool_selection import GROUPS, select_group

        for question in (
            "Write the summary as a Markdown file",
            "Save it as notes.md",
            "Give me a .txt export",
        ):
            group = select_group(question, [])
            self.assertEqual(group, "documents", question)
            self.assertIn("publish_document", GROUPS[group])
        self.assertEqual(select_group("Export this as a CSV", []), "spreadsheets")
        self.assertIn("publish_document", GROUPS["spreadsheets"])


class ProxyHeaderTests(unittest.TestCase):
    def test_proxy_keeps_html_as_nosniff_attachment(self) -> None:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from services.orchestrator import project_ui

        responses = {
            "/api/atlas/html-inline": (
                "text/html",
                {"Content-Disposition": "inline", "Content-Security-Policy": "sandbox"},
            ),
            "/api/atlas/html-bare": ("text/html; charset=utf-8", {}),
            "/api/atlas/markdown": (
                "text/markdown; charset=utf-8",
                {"Content-Disposition": "attachment; filename*=UTF-8''n.md"},
            ),
        }

        class Backend(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                mime, headers = responses[self.path]
                body = b"<p>x</p>"
                self.send_response(200)
                self.send_header("Content-Type", mime)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Backend)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        app = FastAPI()
        app.include_router(project_ui.router)
        try:
            with (
                patch.object(project_ui, "project_mode", return_value=True),
                patch.object(project_ui, "browser_origin"),
                patch.object(
                    project_ui, "verified_subject", AsyncMock(return_value="subject")
                ),
                patch.object(project_ui, "selection", return_value=(None, None)),
                patch.object(
                    project_ui,
                    "broker_identity",
                    AsyncMock(return_value=dict(identity="token")),
                ),
                patch.object(
                    project_ui,
                    "retrieval_url",
                    return_value=f"http://127.0.0.1:{server.server_port}",
                ),
            ):
                client = TestClient(app)
                for path in ("html-inline", "html-bare", "markdown"):
                    with self.subTest(path=path):
                        reply = client.get("/api/atlas/" + path)
                        self.assertEqual(reply.status_code, 200)
                        self.assertEqual(
                            reply.headers["x-content-type-options"], "nosniff"
                        )
                        self.assertTrue(
                            reply.headers["content-disposition"].startswith(
                                "attachment"
                            )
                        )
                self.assertEqual(
                    client.get("/api/atlas/html-inline").headers[
                        "content-security-policy"
                    ],
                    "sandbox",
                )
                self.assertEqual(
                    client.get("/api/atlas/markdown").headers["content-disposition"],
                    "attachment; filename*=UTF-8''n.md",
                )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
