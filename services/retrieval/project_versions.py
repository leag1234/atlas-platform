"""The versions of the files a conversation delivered or changed, in order.

Every version of a file is kept (parent_version_id), but a turn was only given
the current one: nothing said how many there were, who made each of them and in
which turn, and a question about "your first file" was answered from the
conversation, or against the wrong version. This reads the chain of each file
from what the store already holds; it is given with the lease of a Work turn
(project_scoped_api: acquire), so that it costs no request of its own.

A version is made by a Work session when one of its deliverables published it,
or when it was written with an overwrite approval that session asked
(project_work.approved_here); anything else is the person's own. A version
proposed over a file and never applied (declined, expired) is no version of the
chain: it is listed apart, from its approval. The bytes are never here: reading
a version goes through the file routes, which check it as any other read.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from typing import Any

from services.retrieval.project_files import ProjectFiles
from services.retrieval.project_identity import ProjectError
from services.retrieval.project_store import Scope

log = logging.getLogger(__name__)

# The files read for one conversation (the most recently delivered first) and
# the versions of each: bounds of the work of one request, not of what is kept.
FILES = 12
VERSIONS = 500
# What is given of them: of each file its first version and the most recent
# ones, and files while their list holds in this many bytes. The lease is read
# within a bounded answer (project_ui.bounded_json): the list never costs it.
RECENT = 40
NOT_APPLIED = 3
ANSWER_BYTES = 60_000

HERE, ELSEWHERE, PERSON = "conversation", "other_conversation", "person"
REFUSED = (403, 404, 409)


def delivered(scope: Scope, conversation: str) -> list[dict[str, Any]]:
    """The files this conversation delivered or changed, the most recent
    first, each with its versions, oldest first, and what was proposed over it
    here and never applied. A failure costs the turn this list, nothing else."""
    try:
        with scope.db.transaction():
            return _Versions(scope, conversation).files_delivered()
    except Exception as error:  # noqa: BLE001 - the turn works without the list
        log.warning(
            json.dumps({"event": "file_versions_unread", "error": type(error).__name__})
        )
        return []


class _Versions:
    def __init__(self, scope: Scope, conversation: str) -> None:
        self.scope, self.conversation = scope, conversation
        self.files = ProjectFiles(scope)
        self.key = (scope.identity.org, scope.project_id)

    def rows(self, query: str, *values: Any) -> list[dict[str, Any]]:
        return list(self.scope.db.execute(query, (*self.key, *values)).fetchall())

    def files_delivered(self) -> list[dict[str, Any]]:
        sessions = [
            str(row["id"])
            for row in self.rows(
                "SELECT id FROM atlas_projects.resources WHERE org_id=%s AND project_id=%s AND kind='work_session' AND data->>'conversation_id'=%s",
                self.conversation,
            )
        ]
        if not sessions:
            return []
        published = {
            str(row["version_id"]): str(row["at"])
            for row in self.rows(
                "SELECT parent_id AS version_id, data->>'published_at' AS at FROM atlas_projects.resources WHERE org_id=%s AND project_id=%s AND kind='deliverable' AND data->>'session_id'=ANY(%s)",
                sessions,
            )
        }
        moments = [
            (str(row["file_id"]), published[str(row["id"])])
            for row in self.rows(
                "SELECT id, parent_id AS file_id FROM atlas_projects.resources WHERE org_id=%s AND project_id=%s AND kind='version' AND id=ANY(%s::uuid[])",
                list(published),
            )
        ] + [
            (str(row["file_id"]), str(row["at"]))
            for row in self.rows(
                "SELECT execution->'effects'->>'file_id' AS file_id, data->>'created_at' AS at FROM atlas_projects.file_approvals WHERE org_id=%s AND project_id=%s AND data->>'action_kind'='overwrite' AND data->>'session_id'=ANY(%s) AND execution->'effects'->>'file_id' IS NOT NULL",
                sessions,
            )
        ]
        touched: dict[str, str] = {}
        for identifier, at in moments:
            touched[identifier] = max(touched.get(identifier, ""), at)
        if not touched:
            return []
        # The place of each turn in the conversation: the person's messages.
        turns = {
            str(row["id"]): place
            for place, row in enumerate(
                self.rows(
                    "SELECT id FROM atlas_projects.resources WHERE org_id=%s AND project_id=%s AND kind='turn' AND parent_id=%s ORDER BY data->>'created_at',id",
                    self.conversation,
                ),
                1,
            )
        }
        found: list[dict[str, Any]] = []
        size = 0
        for identifier in sorted(touched, key=lambda i: touched[i], reverse=True):
            if len(found) == FILES:
                break
            try:
                file = self.file(identifier, set(sessions), turns)
            except ProjectError as error:
                # Deleted, or no longer readable by this member here.
                if error.status not in REFUSED:
                    raise
                continue
            size += len(json.dumps(file).encode())
            if size > ANSWER_BYTES:
                break
            found.append(file)
        return found

    def file(
        self, identifier: str, sessions: set[str], turns: dict[str, int]
    ) -> dict[str, Any]:
        from services.retrieval.project_work import Work

        file = self.files.get("file", identifier)
        Work(self.scope).folder(file["folder_id"])
        rows = {
            str(row["id"]): row
            for row in self.rows(
                "SELECT * FROM atlas_projects.resources WHERE org_id=%s AND project_id=%s AND kind='version' AND parent_id=%s",
                identifier,
            )
        }
        published = {
            str(row["parent_id"]): row["data"]
            for row in self.rows(
                "SELECT parent_id,data FROM atlas_projects.resources WHERE org_id=%s AND project_id=%s AND kind='deliverable' AND parent_id=ANY(%s::uuid[]) ORDER BY data->>'created_at' DESC",
                list(rows),
            )
        }
        asked = self.rows(
            "SELECT data,execution,consumed_at FROM atlas_projects.file_approvals WHERE org_id=%s AND project_id=%s AND data->>'action_kind'='overwrite' AND execution->'effects'->>'file_id'=%s ORDER BY data->>'created_at'",
            identifier,
        )
        # An approval is consumed by the one write that replaces the version it
        # names: that write is the version after it.
        written = {
            str(row["execution"]["effects"]["base_version"]): row
            for row in asked
            if row["consumed_at"] is not None
        }
        chain: list[dict[str, Any]] = []
        current: str | None = str(file["version_id"])
        while current is not None and current in rows and len(chain) < VERSIONS:
            chain.append(rows.pop(current))
            current = chain[-1]["data"]["parent_version_id"]
        versions = []
        for number, row in enumerate(reversed(chain), 1):
            value = row["data"]
            maker = published.get(value["id"])
            session = maker["session_id"] if maker else None
            turn = maker["turn_id"] if maker else None
            if maker is None and (
                approval := written.get(str(value["parent_version_id"]))
            ):
                session = approval["data"]["session_id"]
                turn = approval["execution"]["request_id"]
            versions.append(
                dict(
                    number=number,
                    version_id=value["id"],
                    created_at=value["created_at"],
                    size_bytes=value["size_bytes"],
                    sha256=value["sha256"],
                    made_by=(HERE if session in sessions else ELSEWHERE)
                    if session is not None
                    # Written by a turn that is no longer known: not said.
                    else (None if value["origin"] == "work" else PERSON),
                    message=turns.get(str(turn)) if session in sessions else None,
                    deliverable_id=maker["id"] if maker else None,
                    kept=self.kept(row),
                )
            )
        numbers = {entry["version_id"]: entry["number"] for entry in versions}
        # The same content asked again, turn after turn, is one proposal: it
        # stands as it was left last.
        proposed = {
            str(row["execution"]["effects"]["sha256"]): row
            for row in asked
            if row["consumed_at"] is None and row["data"]["session_id"] in sessions
        }
        held = {entry["sha256"] for entry in versions}
        return dict(
            file_id=file["id"],
            folder_id=file["folder_id"],
            name=file["relative_path"],
            versions=versions[:1] + versions[1:][-RECENT:],
            # Versions older than the first one here are no longer stored.
            cut=current is not None,
            not_applied=[
                dict(
                    over=numbers.get(str(effects["base_version"])),
                    created_at=row["data"]["created_at"],
                    size_bytes=effects["size_bytes"],
                    sha256=digest,
                    outcome=outcome(row["data"]),
                    message=turns.get(str(row["execution"]["request_id"])),
                )
                for digest, row in proposed.items()
                if digest not in held and (effects := row["execution"]["effects"])
            ][-NOT_APPLIED:],
        )

    def kept(self, row: dict[str, Any]) -> bool:
        """Whether the version can still be read (deleted, or past the time an
        earlier version is kept: no)."""
        try:
            value = self.files.checked("version", row)
        except ProjectError as error:
            if error.status not in REFUSED:
                raise
            return False
        return bool(value["availability"] == "available")


def outcome(approval: dict[str, Any]) -> str:
    """Why a proposed version was not applied, from its approval as it stands."""
    if approval["decision"] == "denied":
        return "declined"
    expires = datetime.fromisoformat(str(approval["expires_at"]))
    if approval["decision"] == "pending" and expires > datetime.now(timezone.utc):
        return "awaiting_approval"
    return "expired"
