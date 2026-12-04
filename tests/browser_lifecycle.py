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
            try:
                cls._browser = cls._playwright.chromium.launch()
            except Exception:
                # Without a browser, Playwright must not stay started: its event
                # loop would break every asyncio test that runs afterwards.
                cls._playwright.stop()
                cls._playwright = None
                raise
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
