"""A picture made for an API key is read with that key; a browser's links do not change."""

import base64
import os
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient
from starlette.middleware.base import RequestResponseEndpoint

from services.orchestrator import api_key_edge, image_store
from services.orchestrator.pictures import choice, reference, routes, store, turn

PUBLIC = "https://atlas.example.test"


def png() -> str:
    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    raw = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 8, 8, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress((b"\0" + b"\1\2\3" * 8) * 8))
        + chunk(b"IEND", b"")
    )
    return "data:image/png;base64," + base64.b64encode(raw).decode()


class Principal:
    def __init__(self, subject: str) -> None:
        self.subject, self.id, self.scopes = subject, subject, ("assistant",)


class ApiKeyImageTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        environment = patch.dict(
            os.environ,
            {"ATLAS_IMAGE_DIR": folder.name, "ATLAS_PUBLIC_URL": PUBLIC + "/"},
        )
        environment.start()
        self.addCleanup(environment.stop)
        # The key routes alone, with the principal the real edge would set.
        app = FastAPI()
        app.include_router(api_key_edge.app.router)

        @app.middleware("http")
        async def principal(
            request: Request, call_next: RequestResponseEndpoint
        ) -> Response:
            request.state.api_key = Principal(request.headers.get("x-test", "nobody"))
            return await call_next(request)

        self.api = TestClient(app, follow_redirects=False)
        browser = FastAPI()
        browser.include_router(image_store.router)
        browser.include_router(routes.router)
        self.browser = TestClient(browser, follow_redirects=False)

    def made(self, subject: str | None) -> str:
        token = image_store.key_subject.set(subject)
        try:
            return image_store.store(png())
        finally:
            image_store.key_subject.reset(token)

    def status(self, path: str, subject: str) -> int:
        return int(self.api.get(path, headers={"x-test": subject}).status_code)

    def test_a_browser_picture_keeps_its_link_and_opens_as_before(self) -> None:
        url = self.made(None)
        key = url.rsplit("/", 1)[-1]
        self.assertEqual(url, f"{PUBLIC}/images/{key}")
        self.assertEqual(sorted(p.suffix for p in self.root.iterdir()), [".png"])
        # The front door sends its own identity header only.
        for headers in ({}, {"X-Atlas-User": "alice@example.test"}):
            got = self.browser.get(f"/images/{key}", headers=headers)
            self.assertEqual(got.status_code, 200)
        self.assertEqual(self.status(f"/images/{key}", "robot@example.test"), 404)

    def test_the_key_that_made_a_picture_reads_it_and_no_other(self) -> None:
        url = self.made("robot@example.test")
        key = url.rsplit("/", 1)[-1]
        self.assertEqual(url, f"{PUBLIC}/api/atlas/v1/images/{key}")
        got = self.api.get(f"/images/{key}", headers={"x-test": "robot@example.test"})
        self.assertEqual(
            (got.status_code, got.headers["content-type"]), (200, "image/png")
        )
        self.assertEqual(got.content, (self.root / (key + ".png")).read_bytes())
        self.assertEqual(self.status(f"/images/{key}", "other@example.test"), 404)
        for bad in ("not-hex", "0" * 32, "..%2f" + key):
            self.assertEqual(self.status(f"/images/{bad}", "robot@example.test"), 404)
        (self.root / (key + ".png")).unlink()
        (self.root / (key + ".png")).symlink_to(self.root / "elsewhere.png")
        self.assertEqual(self.status(f"/images/{key}", "robot@example.test"), 404)

    def test_a_drawing_in_svg_follows_the_same_rule(self) -> None:
        token = image_store.key_subject.set("robot@example.test")
        try:
            url = image_store.store_svg("<svg xmlns='http://www.w3.org/2000/svg'/>")
        finally:
            image_store.key_subject.reset(token)
        key = url.rsplit("/", 1)[-1]
        self.assertEqual(url, f"{PUBLIC}/api/atlas/v1/images/svg/{key}")
        self.assertEqual(self.status(f"/images/svg/{key}", "robot@example.test"), 200)
        self.assertEqual(self.status(f"/images/svg/{key}", "other@example.test"), 404)
        browser = image_store.store_svg("<svg xmlns='http://www.w3.org/2000/svg'/>")
        self.assertEqual(browser, f"{PUBLIC}/images/svg/{browser.rsplit('/', 1)[-1]}")

    def test_proposals_are_opened_with_the_key(self) -> None:
        for subject, prefix in (("robot@example.test", "/api/atlas/v1"), (None, "")):
            urls = [self.made(subject), self.made(subject)]
            picture_set = store.create(
                "robot@example.test",
                "en",
                "Kite",
                [
                    store.Candidate(svg="<svg/>", image_key=u.rsplit("/", 1)[-1])
                    for u in urls
                ],
            )
            links = turn.picture_links(picture_set, urls)
            path = f"/images/picture/{picture_set.set_id}/2"
            self.assertEqual(links[1], PUBLIC + prefix + path)
            # A link sent back by the client names the same set in both forms.
            self.assertEqual(choice.SET_LINK.findall(links[1]), [picture_set.set_id])
            self.assertEqual(
                reference.SHOWN.findall(links[1]), [(picture_set.set_id, "2")]
            )
            client = self.api if subject else self.browser
            got = client.get(path, headers={"x-test": "robot@example.test"})
            self.assertEqual(got.status_code, 303)
            self.assertEqual(
                got.headers["location"],
                f"{prefix}/images/{picture_set.candidates[1].image_key}",
            )
            self.assertEqual(self.status(path, "other@example.test"), 404)
            self.assertEqual(self.status(path[:-1] + "9", "robot@example.test"), 404)


if __name__ == "__main__":
    unittest.main()
