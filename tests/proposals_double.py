"""The store's side of the changes that wait for the person (project_proposals.py),
in memory, for the tests of the turns: what is proposed, what the person answers
while the turn looks, and what becomes of it afterwards."""

from __future__ import annotations

import base64
from collections.abc import Callable
from typing import Any
from uuid import uuid4


class Proposals:
    """answer gives what the person does with the next change: "allowed" or
    "denied" while the turn looks, "waiting", or "expired" once the turn is over
    (over). apply writes accepted bytes and returns their deliverable."""

    def __init__(
        self,
        answer: Callable[[], str],
        apply: Callable[[str, bytes], dict[str, Any] | None],
        conversation: str = "",
    ) -> None:
        self.answer, self.apply, self.conversation = answer, apply, conversation
        self.items: list[dict[str, Any]] = []

    def propose(self, data: dict[str, Any], current: str = "") -> dict[str, Any]:
        """current: the digest of the version the project holds."""
        effects = dict(data["effects"])
        for item in self.items:
            if item["state"] == "waiting" and item["file_id"] == effects["file_id"]:
                if item["effects"] == effects:
                    return self.shown(item)
                item["state"] = "replaced"
                if effects["sha256"] == current:
                    return self.shown(item)
        item = dict(
            id=str(uuid4()),
            state="waiting",
            file_id=effects["file_id"],
            path=effects["path"],
            sha256=effects["sha256"],
            conversation_id=self.conversation,
            effects=effects,
            content=base64.b64decode(data["content"]),
            open_checks=data.get("open_checks") or [],
            answer=self.answer(),
            deliverable=None,
        )
        self.items.append(item)
        return self.shown(item)

    def shown(self, item: dict[str, Any]) -> dict[str, Any]:
        approval = dict(
            id=item["id"],
            action_digest="digest",
            action_kind="overwrite",
            decision=item["state"],
            paths=[item["path"]],
            version_refs=[
                dict(
                    file_id=item["file_id"],
                    version_id=item["effects"]["base_version"],
                )
            ],
        )
        keys = ("id", "state", "file_id", "path", "sha256", "conversation_id")
        shown = {**{key: item[key] for key in keys}, "approval": approval}
        if item["deliverable"] is not None:
            shown["deliverable"] = item["deliverable"]
        return shown

    def public(self, tail: str) -> tuple[int, dict[str, Any]]:
        """GET approvals, and GET approvals/<id>."""
        if tail == "approvals":
            for item in self.items:
                if item["state"] == "waiting" and item["answer"] in (
                    "allowed",
                    "denied",
                ):
                    item["state"] = item["answer"]
                    if item["state"] == "allowed":
                        item["deliverable"] = self.apply(item["path"], item["content"])
            return 200, {"items": [self.shown(item) for item in reversed(self.items)]}
        found = [item for item in self.items if tail == "approvals/" + item["id"]]
        return (200, self.shown(found[0])) if found else (404, {"error": "not_found"})

    def content(self, identifier: str) -> bytes:
        (found,) = [item for item in self.items if item["id"] == identifier]
        held: bytes = found["content"]
        return held

    def over(self) -> None:
        """Time passes after the turn: what nobody answered expires."""
        for item in self.items:
            if item["state"] == "waiting" and item["answer"] == "expired":
                item["state"] = "expired"
