"""Install the versioned image filter through the existing local UI admin API."""

import json
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from urllib.parse import quote
from packages.profiles import (
    MODEL_PROFILE_IMAGE_URL,
    chat_ui_access,
    chat_ui_profiles,
    default_profile,
)
from packages.ports import atlas_ports


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def managed_model(profile: str) -> dict[str, Any]:
    """Return the Open WebUI override without changing the gateway profile id."""
    access = chat_ui_access(profile)
    public = access != "admin"
    meta: dict[str, Any] = {
        "description": "",
        "profile_image_url": MODEL_PROFILE_IMAGE_URL,
        "suggestion_prompts": [],
    }
    if access == "previous":
        # Out of the selector; conversations already on it keep working.
        meta["hidden"] = True
    return {
        "id": profile,
        "name": "Atlas" if public else profile,
        "base_model_id": None,
        "params": {},
        "meta": meta,
        "access_grants": (
            [
                {
                    "principal_type": "user",
                    "principal_id": "*",
                    "permission": "read",
                }
            ]
            if public
            else []
        ),
    }


def configure(
    endpoint: str | None = None, trusted_headers: dict[str, str] | None = None
) -> None:
    base = (endpoint or atlas_ports().url("chat_ui")) + "/api/v1"
    token = ""
    opener = build_opener(NoRedirect)

    def call(path: str, body: dict[str, object] | None = None) -> dict[str, Any] | None:
        request = Request(
            base + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "Content-Type": "application/json",
                **(trusted_headers or {}),
                **({"Authorization": "Bearer " + token} if token else {}),
            },
        )
        try:
            with opener.open(request, timeout=30) as response:
                value = json.load(response)
        except HTTPError as exc:
            if exc.code == 404 and body is None:
                return None
            raise RuntimeError("ui_configuration_http_" + str(exc.code)) from None
        if path == "/functions/list" and isinstance(value, list):
            return {"items": value}
        if not isinstance(value, dict):
            raise RuntimeError("ui_configuration_invalid_response")
        return value

    session = call("/auths/signin", {"email": "admin@localhost", "password": ""})
    if not session or not isinstance(session.get("token"), str):
        raise RuntimeError("ui_configuration_authentication")
    token = session["token"]
    identifier = "atlas_image_references"
    description = "ATLAS M21 managed uploaded-image references"
    source = Path("infra/openwebui_images.py").read_text()
    listing = call("/functions/list")
    if listing is None or not isinstance(listing.get("items"), list):
        raise RuntimeError("ui_configuration_invalid_list")
    exists = any(row.get("id") == identifier for row in listing["items"])
    existing = call("/functions/id/" + identifier) if exists else None
    if existing and existing.get("meta", {}).get("description") != description:
        raise RuntimeError("ui_function_identifier_already_owned")
    if not existing or existing.get("content") != source:
        existing = call(
            "/functions/" + ("id/" + identifier + "/update" if existing else "create"),
            {
                "id": identifier,
                "name": "ATLAS image references",
                "content": source,
                "meta": {"description": description},
            },
        )
    if not existing:
        raise RuntimeError("ui_configuration_missing_function")
    if not existing.get("is_active"):
        call("/functions/id/" + identifier + "/toggle", {})
    if not existing.get("is_global"):
        call("/functions/id/" + identifier + "/toggle/global", {})

    if trusted_headers:
        for profile in chat_ui_profiles():
            current = call("/models/model?id=" + quote(profile))
            call(
                "/models/model/update" if current is not None else "/models/create",
                managed_model(profile),
            )
        # A new conversation starts on the default profile, first in the
        # selector. Unset, the UI takes the first model each account sees: an
        # administrator, who also sees the comparison profiles, started on one
        # of them (staging, 2026-12-01).
        default = default_profile()
        current = call("/configs/models") or {}
        call(
            "/configs/models",
            {
                "DEFAULT_MODELS": default,
                "DEFAULT_PINNED_MODELS": current.get("DEFAULT_PINNED_MODELS"),
                "MODEL_ORDER_LIST": [
                    default,
                    *(name for name in chat_ui_profiles() if name != default),
                ],
            },
        )
