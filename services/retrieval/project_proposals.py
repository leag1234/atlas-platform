"""The change of a project file a turn proposes, kept until the person answers.

An overwrite was approved for 120 seconds, by a turn that waited: a person who
came back later found an expired card and had to ask for the work again. The
change is now a proposal of the store. Its exact bytes, their digest, the
version it was made from, the session and the member are kept here, and the
answer applies them: no turn, session or model takes part in it.

What a proposal is:

- an approval (file_approvals) whose decision is "waiting". No session and no
  lease ends it: what closes the approvals of a finished or lost turn looks for
  "pending" and "allowed" ones, and never finds it;
- its bytes, under proposals/ of the project, counted as stored bytes. They are removed once it is answered, replaced or refused, and by the
  scheduler's own pass when nothing touched the project since (sweep).

What an acceptance needs, checked when it is given: the member who asked, the
digest shown, seven days at most, the version the change was made from still
the current one under the same name, and the organization's policy and the
member's rights as they were. Otherwise nothing is written, and the proposal
says which of them changed.

One proposal waits per file: a newer one replaces it, and the same bytes
proposed again are the one that waits already. Only the overwrite of a project
file is kept this way: a deletion, a command on a machine, a repository or a
connector keeps its short approval (project_work.Work.issue).
"""

from __future__ import annotations

import base64
import binascii
from datetime import datetime, timedelta
import difflib
import hashlib
import os
from pathlib import Path
import time
from typing import Any
from urllib.parse import quote
from uuid import UUID

from psycopg.types.json import Jsonb

from services.retrieval import project_work as work_module
from services.retrieval.project_files import ProjectFiles, action_digest, timestamp
from services.retrieval.project_identity import ProjectError
from services.retrieval.project_store import Scope

WAITING = "waiting"
REPLACED = "replaced"
FILE_CHANGED = "file_changed"
RIGHTS_CHANGED = "rights_changed"
DAYS = 7
# What may wait in one project: as many files as one turn saves
# (work_save.MAX_SAVED_FILES). Their bytes are bounded by the organization's
# stored bytes, as the version they become; never by its temporary bytes, which
# every turn needs to start and which days of waiting would hold.
MAX_WAITING = 50
# Given to the page: the proposals of a conversation's recent past.
LISTED = 200
# The change of a text said in lines: its two versions within this many lines,
# the lines given within this many characters.
DIFF_LINES = 2000
DIFF_CHARACTERS = 6000
RESOURCE = "stored_bytes"


def root() -> Path:
    return Path(os.environ.get("ATLAS_DATA_ROOT", "BRAIN/project-data")).resolve()


def summary(before: bytes, after: bytes) -> dict[str, Any]:
    """What a change does: its size before and after and, for two texts of a
    bounded length, the lines added and removed with the first of them."""
    found: dict[str, Any] = dict(size_before=len(before), size_after=len(after))
    try:
        old, new = before.decode().splitlines(), after.decode().splitlines()
    except UnicodeDecodeError:
        return found
    if max(len(old), len(new)) > DIFF_LINES:
        return found
    lines = list(difflib.unified_diff(old, new, lineterm="", n=2))[2:]
    text = "\n".join(lines)
    return dict(
        found,
        added=sum(line.startswith("+") for line in lines),
        removed=sum(line.startswith("-") for line in lines),
        diff=text[:DIFF_CHARACTERS],
        cut=len(text) > DIFF_CHARACTERS,
    )


class Proposals:
    def __init__(self, scope: Scope) -> None:
        self.scope, self.db = scope, scope.db
        self.files = ProjectFiles(scope)
        self.work = work_module.Work(scope)
        self.org, self.project = scope.identity.org, scope.project_id

    # ---- what is kept ------------------------------------------------------------

    def place(self, identifier: str) -> Path:
        return (
            root()
            / "orgs"
            / str(UUID(self.org))
            / "projects"
            / str(UUID(self.project))
            / "proposals"
            / str(UUID(identifier))
        )

    def rows(self, clause: str = "", *values: Any) -> list[dict[str, Any]]:
        """The proposals of the project, the latest first."""
        return list(
            self.db.execute(
                "SELECT * FROM atlas_projects.file_approvals WHERE org_id=%s AND project_id=%s AND execution ? 'proposal'"
                + clause
                + " ORDER BY data->>'created_at' DESC,id LIMIT %s",
                (self.org, self.project, *values, LISTED),
            ).fetchall()
        )

    def waiting(self) -> list[dict[str, Any]]:
        """What waits now; what no longer can is settled first."""
        found = []
        for row in self.rows(" AND data->>'decision'=%s", WAITING):
            if expired(row["data"]):
                self.close(row, "expired")
            elif self.blocked(row) == FILE_CHANGED:
                # Its file has another version, or is gone: so are these bytes.
                self.close(row, FILE_CHANGED)
            else:
                found.append(row)
        return found

    def close(self, row: dict[str, Any], decision: str) -> None:
        """End a proposal that is not applied, and let go of its bytes."""
        value = row["data"]
        value["decision"] = decision
        self.work.update_approval(value)
        answered = decision == "denied"
        self.work.audit(
            value,
            row["execution"]["request_id"],
            "decision" if answered else "outcome",
            decision if answered else "expired",
        )
        self.release(value["id"])

    def release(self, identifier: str) -> None:
        self.scope.reconcile(identifier, RESOURCE, 0)
        self.scope.discarded_files.append(self.place(identifier))

    def bytes_of(self, row: dict[str, Any]) -> bytes:
        try:
            content = self.place(row["data"]["id"]).read_bytes()
        except FileNotFoundError:
            content = b""
        if hashlib.sha256(content).hexdigest() != row["execution"]["effects"]["sha256"]:
            raise ProjectError(503, "dependency_unavailable")
        return content

    # ---- a turn proposes -----------------------------------------------------------

    def propose(self, data: dict[str, Any]) -> dict[str, Any]:
        """Keep the change of a file this turn asks the person to approve. The
        bytes the file already has are no change: the one that waited is
        withdrawn (the turn undid it)."""
        session, lease = self.work.fence(data)
        effects = data["effects"]
        try:
            content = base64.b64decode(data["content"], validate=True)
        except binascii.Error:
            raise ProjectError(422, "invalid_request") from None
        destination = dict(kind="server", ref=self.project)
        paths, versions = self.work.effects(
            "overwrite", effects, destination, len(content)
        )
        if (
            effects["size_bytes"] != len(content)
            or effects["sha256"] != hashlib.sha256(content).hexdigest()
            or effects["file_id"] == self.scope.project_data["instructions_file_id"]
        ):
            raise ProjectError(422, "invalid_request")
        member = self.scope.identity.member
        base = self.files.get("version", effects["base_version"])
        if base["sha256"] == effects["sha256"]:
            for row in self.waiting():
                if (
                    row["execution"]["effects"]["file_id"] == effects["file_id"]
                    and row["data"]["approver_member_id"] == member
                ):
                    self.close(row, REPLACED)
                    return self.described(row)
            raise ProjectError(409, "revision_conflict")
        others = []
        for row in self.waiting():
            if row["execution"]["effects"]["file_id"] != effects["file_id"]:
                others.append(row)
            elif (
                row["execution"]["effects"] == effects
                and row["execution"]["request_id"] == data["request_id"]
                and row["data"]["approver_member_id"] == member
                and self.blocked(row) is None
            ):
                # The same bytes over the same version: this turn asked already.
                return self.described(row)
            else:
                # Asked by an earlier turn, the same bytes included: the change
                # belongs to the turn that asked last. Its card is where the
                # person reads, and its events are its own session's.
                self.close(row, REPLACED)
        if len(others) >= MAX_WAITING:
            raise ProjectError(
                429,
                "quota_exceeded",
                f"waiting changes: measured {len(others) + 1}; limit {MAX_WAITING}",
                measurements=[
                    dict(measured=len(others) + 1, limit=MAX_WAITING, unit="entries")
                ],
            )
        current = self.files.blob_path(
            effects["file_id"], effects["base_version"]
        ).read_bytes()
        value = dict(
            self.files.new(),
            session_id=session["id"],
            requested_by_member_id=member,
            approver_member_id=member,
            actor=dict(kind="member", member_id=member, service=None),
            action_kind="overwrite",
            action_digest=action_digest(self.scope, "overwrite", effects),
            paths=paths,
            version_refs=versions,
            destination=destination,
            maximum_bytes=len(content),
            expires_at=work_module.iso(work_module.now() + timedelta(days=DAYS)),
            decision=WAITING,
            consumed_at=None,
            policy_revision=self.scope.org["revision"],
        )
        execution = dict(
            request_id=data["request_id"],
            generation=lease["generation"],
            effects=effects,
            approver_grant=self.work.grant_stamp(member),
            proposal=dict(
                conversation_id=session["conversation_id"],
                strategy=data["strategy"],
                source_version_ids=data["source_version_ids"],
                change=summary(current, content),
                open_checks=data.get("open_checks") or [],
            ),
        )
        self.scope.reserve(value["id"], {RESOURCE: float(len(content))})
        self.scope.reconcile(value["id"], RESOURCE, float(len(content)))
        self.scope.write_file(self.place(value["id"]), content)
        self.db.execute(
            "INSERT INTO atlas_projects.file_approvals(org_id,project_id,id,data,execution) VALUES(%s,%s,%s,%s,%s)",
            (self.org, self.project, value["id"], Jsonb(value), Jsonb(execution)),
        )
        self.work.audit(value, data["request_id"], "request", "pending")
        return self.described(dict(data=value, execution=execution))

    # ---- the person answers ----------------------------------------------------------

    def blocked(self, row: dict[str, Any]) -> str | None:
        """Why a waiting proposal can no longer be applied, or None."""
        value, effects = row["data"], row["execution"]["effects"]
        try:
            file = self.files.get("file", effects["file_id"])
            self.work.folder(file["folder_id"])
        except ProjectError as error:
            if error.status not in {403, 404, 409}:
                raise
            return FILE_CHANGED if error.status == 404 else RIGHTS_CHANGED
        if (file["version_id"], file["folder_id"], file["relative_path"]) != (
            effects["base_version"],
            effects["folder_id"],
            effects["path"],
        ):
            return FILE_CHANGED
        try:
            grant = self.work.grant_stamp(value["approver_member_id"])
        except ProjectError:
            return RIGHTS_CHANGED
        if (
            value["policy_revision"] != self.scope.org["revision"]
            or grant != row["execution"]["approver_grant"]
        ):
            return RIGHTS_CHANGED
        return None

    def decide(
        self, row: dict[str, Any], answer: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        """The answer of the member who asked: the kept bytes become the next
        version of the file, or nothing is written."""
        value = row["data"]
        if value["approver_member_id"] != self.scope.identity.member:
            raise ProjectError(404, "not_found")
        if value["decision"] != WAITING or expired(value):
            if value["decision"] == WAITING:
                self.close(row, "expired")
            return refusal(ProjectError(410, "approval_expired_or_replayed"))
        if answer["action_digest"] != value["action_digest"]:
            self.work.audit(value, row["execution"]["request_id"], "decision", "denied")
            return refusal(ProjectError(403, "approval_required"))
        if not answer["allow"]:
            self.close(row, "denied")
            return 200, dict(accepted=True, consumed_at=None)
        reason = self.blocked(row)
        if reason is not None:
            self.close(row, reason)
            return refusal(
                ProjectError(409, "revision_conflict")
                if reason == FILE_CHANGED
                else ProjectError(403, "policy_denied")
            )
        return 200, self.applied(row)

    def applied(self, row: dict[str, Any]) -> dict[str, Any]:
        from services.retrieval.project_documents import ScopedProjectDocuments
        from services.retrieval.project_versions import placed

        value, execution = row["data"], row["execution"]
        content = self.bytes_of(row)
        request = execution["request_id"]
        # Its bytes are the version's from here on: never counted twice.
        self.release(value["id"])
        value.update(decision="allowed", consumed_at=timestamp())
        self.work.update_approval(value)
        self.db.execute(
            "UPDATE atlas_projects.file_approvals SET consumed_at=now() WHERE org_id=%s AND project_id=%s AND id=%s",
            (self.org, self.project, value["id"]),
        )
        self.work.audit(value, request, "decision", "allowed")
        identifier = execution["effects"]["file_id"]
        version = self.files.overwrite(self.files.get("file", identifier), content)
        self.work.audit(value, request, "execution", "succeeded")
        file = self.files.get("file", identifier)
        job = self.files.job("ingestion", [version["id"]])
        ScopedProjectDocuments(self.files).ingest(file, content, job)
        proposal = execution["proposal"]
        delivered = self.files.deliver_saved(
            identifier,
            value["id"],
            content,
            proposal["strategy"],
            self.readable(proposal["source_version_ids"]),
        )
        result = dict(accepted=True, consumed_at=value["consumed_at"])
        if delivered is not None:
            (result["deliverable"],) = placed(self.files, [delivered])
        return result

    def readable(self, versions: list[str]) -> list[str]:
        """The sources of the change that are still there: one deleted since
        would take the new version away with it."""
        kept = []
        for version in versions:
            try:
                self.files.check_sources([version])
                kept.append(version)
            except ProjectError as error:
                if error.status not in {403, 404, 409}:
                    raise
        return kept

    # ---- what the page and the next turn read ------------------------------------------

    def own(self, identifier: str) -> dict[str, Any]:
        """A proposal of this member, or 404."""
        for row in self.rows(" AND id=%s", str(UUID(identifier))):
            if row["data"]["approver_member_id"] == self.scope.identity.member:
                return row
        raise ProjectError(404, "not_found")

    def described(self, row: dict[str, Any]) -> dict[str, Any]:
        """A proposal as it stands now: its approval, what it changes, and
        whether it can still be accepted."""
        value, execution = row["data"], row["execution"]
        state = value["decision"]
        if state == WAITING:
            state = "expired" if expired(value) else self.blocked(row) or WAITING
        return dict(
            id=value["id"],
            state=state,
            approval=dict(value, decision=state),
            file_id=execution["effects"]["file_id"],
            path=execution["effects"]["path"],
            sha256=execution["effects"]["sha256"],
            request_id=execution["request_id"],
            conversation_id=execution["proposal"]["conversation_id"],
            change=execution["proposal"]["change"],
            open_checks=execution["proposal"].get("open_checks") or [],
        )

    def listing(self) -> list[dict[str, Any]]:
        """This member's proposals, the latest first; settling what expired
        gives its bytes back."""
        if self.scope.role in {"owner", "editor"}:
            self.waiting()
        return [
            self.described(row)
            for row in self.rows(
                " AND data->>'approver_member_id'=%s", self.scope.identity.member
            )
        ]

    def one(self, identifier: str) -> dict[str, Any]:
        """One proposal, with the deliverable its acceptance made."""
        from services.retrieval.project_versions import placed

        row = self.own(identifier)
        found = self.described(row)
        if row["consumed_at"] is not None:
            made = self.db.execute(
                "SELECT d.data FROM atlas_projects.resources v JOIN atlas_projects.resources d ON d.org_id=v.org_id AND d.project_id=v.project_id AND d.kind='deliverable' AND d.parent_id=v.id WHERE v.org_id=%s AND v.project_id=%s AND v.kind='version' AND v.data->>'parent_version_id'=%s AND v.data->>'sha256'=%s ORDER BY d.data->>'created_at' LIMIT 1",
                (
                    self.org,
                    self.project,
                    row["execution"]["effects"]["base_version"],
                    row["execution"]["effects"]["sha256"],
                ),
            ).fetchone()
            if made is not None:
                (found["deliverable"],) = placed(self.files, [made["data"]])
        return found

    def content(self, identifier: str) -> tuple[int, bytes, dict[str, str]]:
        """The exact bytes an acceptance would write, as a download."""
        row = self.own(identifier)
        if row["data"]["decision"] != WAITING or expired(row["data"]):
            raise ProjectError(410, "approval_expired_or_replayed")
        name = row["execution"]["effects"]["path"]
        return (
            200,
            self.bytes_of(row),
            {
                "Content-Type": "application/octet-stream",
                "Content-Disposition": "attachment; filename*=UTF-8''"
                + quote(name, safe=""),
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "sandbox",
            },
        )


def expired(value: dict[str, Any]) -> bool:
    return datetime.fromisoformat(str(value["expires_at"])) <= work_module.now()


def refusal(error: ProjectError) -> tuple[int, dict[str, Any]]:
    """Answered, not raised: what was recorded of it stays."""
    return error.status, error.body


SWEEP_SECONDS = 3600.0
_swept = [0.0]


def sweep() -> int:
    """Remove the bytes of proposals past their time that nothing touched
    since: with the scheduler's pass, at most once an hour."""
    if time.monotonic() - _swept[0] < SWEEP_SECONDS and _swept[0]:
        return 0
    _swept[0] = time.monotonic()
    limit, removed = work_module.now().timestamp() - (DAYS + 1) * 86400, 0
    for path in root().glob("orgs/*/projects/*/proposals/*"):
        try:
            if path.stat().st_mtime < limit:
                path.unlink()
                removed += 1
        except FileNotFoundError:
            continue
    return removed
