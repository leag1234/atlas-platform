"""Per-member data purge used before deleting an account identity."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import sqlite3
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from services.orchestrator.api_keys import configured_store
from services.orchestrator.artifact_store import _blob_path, _connect, root
from services.orchestrator.conversation_privacy import connection as privacy_connection
from services.orchestrator.request_owners import (
    connect as request_owners_connect,
    digest as request_owner_digest,
)
from services.retrieval.connector_store import configured_store as connector_store
from services.retrieval.user_memory import UserMemory


log = logging.getLogger("atlas.account_purge")


class PurgeError(Exception):
    def __init__(self, remaining: list[str]) -> None:
        super().__init__("purge_incomplete")
        self.remaining = remaining


def _sqlite(path: Path) -> sqlite3.Connection:
    if path.parent.is_symlink() or path.is_symlink():
        raise OSError("unsafe_sqlite_store")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=5)
    return connection


def _purge_budget(member: str, email: str) -> None:
    path = Path(os.environ.get("ATLAS_DATA_DIR", "BRAIN")) / "daily-budget.sqlite"
    if not path.exists():
        return
    with _sqlite(path) as db:
        db.execute("DELETE FROM budget_ledger WHERE user=?", (member,))
        db.execute("DELETE FROM budget_alias WHERE bucket=?", (member,))
        db.execute(
            "DELETE FROM budget_alias WHERE email=?",
            (email.strip().casefold(),),
        )


def _purge_artifacts(member: str) -> None:
    if not root().exists():
        return
    db = _connect()
    try:
        with db:
            owner = request_owner_digest(member)
            rows = db.execute(
                "SELECT id FROM artifacts WHERE owner=?", (owner,)
            ).fetchall()
            for (artifact_id,) in rows:
                db.execute("DELETE FROM versions WHERE artifact_id=?", (artifact_id,))
                db.execute("DELETE FROM artifacts WHERE id=?", (artifact_id,))
        for (artifact_id,) in rows:
            shutil.rmtree(_blob_path(artifact_id, 1).parent, ignore_errors=True)
    finally:
        db.close()


def _purge_images(member: str) -> None:
    directory = Path(os.environ.get("ATLAS_IMAGE_DIR", "BRAIN/generated-images"))
    if not directory.exists():
        return
    digest = hashlib.sha256(member.encode()).hexdigest()
    index_path = directory / "upload-index.json"
    index = json.loads(index_path.read_text()) if index_path.exists() else {}
    if not isinstance(index, dict):
        raise ValueError("invalid_image_index")
    for path in directory.iterdir():
        if (
            path.suffix in {".owner", ".key"}
            and path.is_file()
            and path.read_text() == digest
        ):
            key = path.stem
            for suffix in (".png", ".svg", ".json", ".owner", ".key"):
                (directory / (key + suffix)).unlink(missing_ok=True)
            index = {
                reference: value for reference, value in index.items() if value != key
            }
    temporary = directory / ("upload-index-" + os.urandom(8).hex() + ".tmp")
    with temporary.open("w") as output:
        json.dump(index, output)
    os.replace(temporary, index_path)


def _purge_privacy(member: str) -> None:
    with privacy_connection() as db:
        db.execute("DELETE FROM conversation_privacy WHERE user=?", (member,))


def _purge_request_owners(member: str) -> None:
    db = request_owners_connect()
    try:
        with db:
            db.execute(
                "DELETE FROM request_owners WHERE owner=?",
                (hashlib.sha256(member.strip().lower().encode()).hexdigest(),),
            )
    finally:
        db.close()


def _purge_api_keys(member: str) -> None:
    store = configured_store()
    for key in store.list_keys():
        if key.get("member_id") == member:
            store.delete(str(key["id"]))


def _purge_user_memory(member: str) -> None:
    memory = UserMemory(
        path=Path(os.environ.get("ATLAS_USER_MEMORY_DB", "BRAIN/user-memory.sqlite"))
    )
    for org in _memory_orgs(member, memory):
        memory.delete(org, member)
        sqlite_store = memory.sqlite
        if sqlite_store is None:
            raise OSError("user_memory_store_unavailable")
        with sqlite_store.connection() as db:
            db.execute(
                "DELETE FROM user_memory WHERE org=? AND subject=?", (org, member)
            )


def _memory_orgs(member: str, memory: UserMemory) -> list[str]:
    if memory.sqlite is None:
        raise OSError("user_memory_store_unavailable")
    with memory.sqlite.connection() as db:
        rows = db.execute(
            "SELECT org FROM user_memory WHERE subject=?", (member,)
        ).fetchall()
    return [str(row[0]) for row in rows]


def _purge_connectors(member: str) -> None:
    store = connector_store()
    for org in _connector_orgs(store, member):
        with store.connect() as db:
            db.execute("DELETE FROM entries WHERE org=? AND owner=?", (org, member))


def _connector_orgs(store: Any, member: str) -> list[str]:
    with store.connect() as db:
        rows = db.execute(
            "SELECT DISTINCT org FROM entries WHERE owner=?", (member,)
        ).fetchall()
    return [str(row[0]) for row in rows]


def _purge_projects(member: str, email: str) -> None:
    dsn = os.environ.get("ATLAS_PROJECT_DSN", "")
    if not dsn:
        raise OSError("project_store_unavailable")
    from services.retrieval.project_store import ProjectPool, ScopedProjects
    from services.retrieval.project_identity import Identity

    pool = ProjectPool(dsn)
    try:
        with pool.connection() as db:
            rows = db.execute(
                "SELECT org_id,id,revision FROM atlas_projects.members WHERE subject=%s",
                (email,),
            ).fetchall()
            for row in rows:
                organization = db.execute(
                    "SELECT revision FROM atlas_projects.organizations WHERE org_id=%s",
                    (row["org_id"],),
                ).fetchone()
                if organization is None:
                    raise OSError("project_store_unavailable")
                identity = Identity(
                    subject=email,
                    member=str(row["id"]),
                    org=str(row["org_id"]),
                    project=None,
                    membership_revision=int(row["revision"]),
                    policy_revision=int(organization["revision"]),
                    expires=int(time.time()) + 60,
                )
                projects = db.execute(
                    "SELECT id FROM atlas_projects.projects WHERE org_id=%s AND owner_member_id=%s",
                    (row["org_id"], row["id"]),
                ).fetchall()
                for project in projects:
                    with ScopedProjects(pool).scope(
                        identity, str(row["org_id"]), str(project["id"])
                    ) as scope:
                        scope.delete_project(None)
                db.execute(
                    "DELETE FROM atlas_projects.scheduled_tasks "
                    "WHERE org_id=%s AND owner_member_id=%s",
                    (row["org_id"], row["id"]),
                )
                db.execute(
                    "DELETE FROM atlas_projects.grants g USING atlas_projects.projects p "
                    "WHERE p.org_id=g.org_id AND p.id=g.project_id "
                    "AND g.org_id=%s AND g.member_id=%s AND p.owner_member_id<>%s",
                    (row["org_id"], row["id"], row["id"]),
                )
                db.execute(
                    "DELETE FROM atlas_projects.resources WHERE org_id=%s "
                    "AND data->>'owner_member_id'=%s",
                    (row["org_id"], str(row["id"])),
                )
                db.execute(
                    "DELETE FROM atlas_projects.resources WHERE org_id=%s "
                    "AND data->>'created_by_member_id'=%s",
                    (row["org_id"], str(row["id"])),
                )
                with ScopedProjects(pool).scope(identity, str(row["org_id"])) as scope:
                    scope.db.execute(
                        "DELETE FROM atlas_projects.members WHERE org_id=%s AND id=%s",
                        (row["org_id"], row["id"]),
                    )
    finally:
        pool.close()


def _request(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    body: bytes | None = None,
) -> tuple[int, bytes]:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if body is not None:
        headers["Content-Type"] = "application/json"
    request = Request(url, data=body, headers=headers, method=method)
    try:
        with urlopen(request, timeout=10) as response:
            return response.status, response.read()
    except HTTPError as error:
        return error.code, error.read()
    except URLError as error:
        raise OSError("webui_unavailable") from error


def _purge_open_webui(member: str) -> None:
    base = os.environ.get("ATLAS_WEBUI_URL", "").rstrip("/")
    token = os.environ.get("ATLAS_WEBUI_ADMIN_TOKEN", "")
    domain = os.environ.get("ATLAS_GATE_EMAIL_DOMAIN", "").strip().lstrip("@")
    if not base or not token or not domain:
        raise OSError("webui_unavailable")
    email = member + "@" + domain
    user_id = ""
    page = 1
    while True:
        status, body = _request(
            base
            + "/api/v1/users/?query="
            + urllib.parse.quote(email)
            + "&page="
            + str(page),
            token=token,
        )
        if status != 200:
            raise OSError("webui_unavailable")
        users = json.loads(body)
        items = users.get("users", []) if isinstance(users, dict) else users
        if not isinstance(items, list):
            raise OSError("webui_unavailable")
        match = next(
            (
                str(user.get("id", ""))
                for user in items
                if isinstance(user, dict)
                and str(user.get("email", "")).casefold() == email.casefold()
            ),
            "",
        )
        if match:
            user_id = match
            break
        total = users.get("total", 0) if isinstance(users, dict) else len(items)
        if not isinstance(total, int) or page * 30 >= total:
            break
        page += 1
    if not user_id:
        return
    status, _ = _request(
        base + "/api/v1/users/" + user_id, method="DELETE", token=token
    )
    if status not in (200, 204):
        raise OSError("webui_unavailable")


def purge_member_data(member: str, email: str) -> None:
    if not member.startswith("k-") or len(member) != 18:
        raise ValueError("invalid_member")
    steps: dict[str, Callable[[], None]] = {
        "budget": lambda: _purge_budget(member, email),
        "artifacts": lambda: _purge_artifacts(member),
        "images": lambda: _purge_images(member),
        "privacy": lambda: _purge_privacy(member),
        "request_owners": lambda: _purge_request_owners(member),
        "api_keys": lambda: _purge_api_keys(member),
        "user_memory": lambda: _purge_user_memory(member),
        "connectors": lambda: _purge_connectors(member),
        "projects": lambda: _purge_projects(member, email),
        "open_webui": lambda: _purge_open_webui(member),
    }
    remaining: list[str] = []
    for name, step in steps.items():
        try:
            step()
        except Exception:
            log.warning("account_purge_step_failed store=%s", name)
            remaining.append(name)
    if remaining:
        raise PurgeError(remaining)
