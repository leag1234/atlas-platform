"""A process-local Playwright lifecycle shared by browser tests."""

from __future__ import annotations

from typing import Any


class SharedPlaywright:
    _playwright: Any = None
    _browser: Any = None
    _users = 0

    @classmethod
    def start(cls) -> tuple[Any, Any]:
        if cls._users == 0:
            from playwright.sync_api import sync_playwright

            cls._playwright = sync_playwright().start()
            cls._browser = cls._playwright.chromium.launch()
        cls._users += 1
        return cls._browser, cls._playwright

    @classmethod
    def stop(cls) -> None:
        cls._users = max(0, cls._users - 1)
        if cls._users:
            return
        if cls._browser is not None:
            cls._browser.close()
            cls._browser = None
        if cls._playwright is not None:
            cls._playwright.stop()
            cls._playwright = None
