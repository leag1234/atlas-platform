"""Canonical conversations and the approved private Chat transcript transaction."""

from __future__ import annotations

import hashlib
import json
from typing import Any
from uuid import UUID

from psycopg.types.json import Jsonb

from services.retrieval.project_documents import ScopedProjectDocuments
from services.retrieval.project_files import ProjectFiles
from services.retrieval.project_identity import ProjectError
from services.retrieval.project_ledger import BYTE_KEYS, MODEL_KINDS, append
from services.retrieval.project_store import Scope
from services.retrieval.project_work import Work, empty_usage
from services.retrieval.project_work_contract import validate
from services.retrieval.project_policy import ConversationImport


SEARCH_LIMIT = 50
SNIPPET_LIMIT = 300
REPLAY_EVENT_LIMIT = 120_000


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def artifact_link_text(part: Any) -> str:
    """Rebuild the markdown app link the chat renderer turns into the side view."""
    from urllib.parse import quote

    fragment = quote(
        f"atlas-view=app&title={part.title}&artifact={part.artifact}"
        f"&version={part.version}&slot={part.slot}",
        safe="=&",
    )
    prefix = f"/api/atlas/artifacts/{part.artifact}/versions/{part.version}"
    label = part.title or "Open app"
    return f"[{label}]({prefix}/open#{fragment})"


class Transcript:
    def __init__(self, scope: Scope) -> None:
        self.scope = scope
        self.files = ProjectFiles(scope)
        self.db, self.org, self.project = scope.db, scope.identity.org, scope.project_id

    def create(self, data: dict[str, Any]) -> dict[str, Any]:
        validate("ConversationCreate", data)
        value = dict(
            self.files.new(),
            **data,
            owner_member_id=self.scope.identity.member,
            last_action="chat",
            legacy_chat_id=None,
            visibility="private",
        )
        self.files.put("conversation", value)
        self.scope.event("conversation_created", self.project)
        return value

    def _own(self, conversation: str) -> dict[str, Any]:
        """Resolve a conversation the caller may manage: invisible is 404, not authored is 403."""
        value = self.files.get("conversation", conversation)
        if value["owner_member_id"] != self.scope.identity.member:
            raise ProjectError(403, "permission_denied")
        return value

    def patch(
        self, conversation: str, data: Any, expected: str | None
    ) -> dict[str, Any]:
        value = self._own(conversation)
        self.scope.match(value, expected)
        if (
            not isinstance(data, dict)
            or not data
            or set(data)
            - {
                "title",
                "archived",
                "chat_binding",
            }
        ):
            raise ProjectError(422, "invalid_request")
        if "title" in data:
            title = data["title"]
            if not isinstance(title, str) or not 1 <= len(title.strip()) <= 200:
                raise ProjectError(422, "invalid_request")
            value["title"] = title.strip()
        if "archived" in data:
            if not isinstance(data["archived"], bool):
                raise ProjectError(422, "invalid_request")
            value["archived"] = data["archived"]
        if "chat_binding" in data:
            binding = data["chat_binding"]
            if not isinstance(binding, dict) or set(binding) != {
                "chat_conversation_id",
                "work_session_id",
            }:
                raise ProjectError(422, "invalid_request")
            chat_id = binding["chat_conversation_id"]
            session_id = binding["work_session_id"]
            if (
                not isinstance(chat_id, str)
                or not 1 <= len(chat_id) <= 120
                or not isinstance(session_id, str)
            ):
                raise ProjectError(422, "invalid_request")
            try:
                UUID(session_id)
            except ValueError:
                raise ProjectError(422, "invalid_request") from None
            value["chat_binding"] = {
                "chat_conversation_id": chat_id,
                "work_session_id": str(UUID(session_id)),
            }
        self.files.save(value)
        self.scope.db.execute(
            "INSERT INTO atlas_projects.audit(org_id,id,member_id,project_id,kind,details) VALUES(%s,gen_random_uuid(),%s,%s,'conversation_updated',%s)",
            (
                self.org,
                self.scope.identity.member,
                self.project,
                Jsonb(dict(conversation_id=value["id"], fields=sorted(data))),
            ),
        )
        return value

    def delete(self, conversation: str, expected: str | None) -> None:
        """Tombstone the conversation and its turns; project deliverables stay."""
        value = self._own(conversation)
        self.scope.match(value, expected)
        turns = self.files.listing("turn", value["id"])
        if any(turn["state"] == "running" for turn in turns):
            raise ProjectError(
                409,
                "session_busy",
                "Conversation busy; retry after the running turn completes",
            )
        for turn in turns:
            self.files.tombstone(turn)
            # Deleted content must not linger in the row until a purge.
            turn["content_refs"] = []
            self.files.save(turn)
        self.files.tombstone(value)
        self.files.save(value)
        self.scope.db.execute(
            "INSERT INTO atlas_projects.audit(org_id,id,member_id,project_id,kind,details) VALUES(%s,gen_random_uuid(),%s,%s,'conversation_deleted',%s)",
            (
                self.org,
                self.scope.identity.member,
                self.project,
                Jsonb(
                    dict(
                        conversation_id=value["id"],
                        turn_count=len(turns),
                        purge_at=value["purge_at"],
                    )
                ),
            ),
        )

    def listing(self, archived: bool = False) -> list[dict[str, Any]]:
        """Visible conversations (own and shared); archived ones only on request."""
        return [
            value
            for value in self.files.listing("conversation")
            if bool(value.get("archived", False)) == archived
        ]

    def chat_binding(self, chat_conversation_id: str) -> dict[str, Any] | None:
        """The project conversation and Work session bound to a native chat id."""
        for value in self.files.listing("conversation"):
            binding = value.get("chat_binding")
            if (
                isinstance(binding, dict)
                and binding.get("chat_conversation_id") == chat_conversation_id
            ):
                return value
        return None

    def search(self, query: str, archived: bool = False) -> list[dict[str, Any]]:
        """The caller's own conversations whose title or turn text contains query."""
        needle = query.strip()
        if not needle:
            return []
        folded = needle.lower()
        pattern = (
            "%"
            + needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            + "%"
        )
        rows = self.db.execute(
            """SELECT c.id FROM atlas_projects.resources c
            WHERE c.org_id=%s AND c.project_id=%s AND c.kind='conversation'
            AND c.data->>'owner_member_id'=%s AND c.data->>'deleted_at' IS NULL
            AND coalesce((c.data->>'archived')::boolean,false)=%s
            AND (c.data->>'title' ILIKE %s ESCAPE '\\' OR EXISTS (
              SELECT 1 FROM atlas_projects.resources t,
              jsonb_array_elements(t.data->'content_refs') r
              WHERE t.org_id=c.org_id AND t.project_id=c.project_id
              AND t.kind='turn' AND t.parent_id=c.id
              AND t.data->>'deleted_at' IS NULL AND r->>'text' ILIKE %s ESCAPE '\\'))
            ORDER BY c.data->>'updated_at' DESC, c.id""",
            (
                self.org,
                self.project,
                self.scope.identity.member,
                archived,
                pattern,
                pattern,
            ),
        ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            try:
                conversation = self._own(str(row["id"]))
            except ProjectError as exc:
                if exc.status not in {403, 404}:
                    raise
                continue
            snippet = self._snippet(conversation, folded)
            if snippet is None:
                continue
            result.append(
                dict(
                    id=conversation["id"],
                    title=conversation["title"],
                    updated_at=conversation["updated_at"],
                    snippet=snippet,
                )
            )
            if len(result) == SEARCH_LIMIT:
                break
        return result

    def _snippet(self, conversation: dict[str, Any], folded: str) -> str | None:
        for turn in self.files.listing("turn", conversation["id"]):
            try:
                # The same source check as reading turns: no text from lost sources.
                self.sources(turn)
            except ProjectError as exc:
                if exc.status not in {403, 404, 409}:
                    raise
                continue
            for ref in turn["content_refs"]:
                text = ref.get("text") or ""
                position = text.lower().find(folded)
                if position >= 0:
                    start = max(0, position - 60)
                    end = min(len(text), position + len(folded) + 100)
                    snippet = (
                        ("…" if start else "")
                        + " ".join(text[start:end].split())
                        + ("…" if end < len(text) else "")
                    )
                    return snippet[:SNIPPET_LIMIT]
        title = conversation["title"]
        if folded in title.lower():
            return " ".join(title.split())[:SNIPPET_LIMIT]
        return None

    def import_conversation(self, data: dict[str, Any]) -> dict[str, Any]:
        """Persist browser-normalized native chat content without reading WebUI storage."""
        incoming = ConversationImport.model_validate(data)
        # Import is intentionally more restrictive than ordinary chat creation:
        # it changes the user's native-chat lifecycle and must land in an editable project.
        if self.scope.role not in {"owner", "editor"}:
            raise ProjectError(403, "permission_denied")
        messages = incoming.messages
        total = sum(len(message.content.encode("utf-8")) for message in messages)
        limit = min(int(self.scope.policy["quotas"]["upload_bytes"]), 4 * 1024 * 1024)
        if total > limit:
            raise ProjectError(
                413,
                "size_limit",
                f"import: measured {total} bytes; limit {limit} bytes",
                measurements=[dict(measured=total, limit=limit, unit="bytes")],
            )
        conversation = self.create({"title": incoming.title})
        conversation["created_at"] = messages[0].created_at
        conversation["updated_at"] = messages[-1].created_at
        self.files.save(conversation)
        instructions = self.files.instructions()["version"]
        for ordinal, message in enumerate(messages):
            attachments = []
            for file_id in message.attachment_file_ids:
                file = self.files.get("file", str(file_id))
                attachments.append(file["version_id"])
            for part in message.parts:
                if part.type == "file" and part.file_id:
                    file = self.files.get("file", str(part.file_id))
                    attachments.append(file["version_id"])
            refs = sorted(set(attachments + [instructions]))
            self.check_sources(refs)
            content_refs = [
                dict(
                    kind="question" if message.role == "user" else "answer",
                    text=message.content,
                    file_version_id=None,
                )
            ]
            for part in message.parts:
                if part.type == "text" and part.text.strip():
                    content_refs.append(
                        dict(
                            kind="question" if message.role == "user" else "answer",
                            text=part.text,
                            file_version_id=None,
                        )
                    )
                elif part.type == "artifact_link" and part.artifact and part.version:
                    content_refs.append(
                        dict(
                            kind="artifact_link",
                            text=artifact_link_text(part),
                            file_version_id=None,
                        )
                    )
                elif part.type == "file" and part.file_id:
                    file = self.files.get("file", str(part.file_id))
                    content_refs.append(
                        dict(
                            kind="file",
                            text=part.text
                            or file.get("relative_path", "").split("/")[-1]
                            or "file",
                            file_version_id=file["version_id"],
                        )
                    )
            turn = dict(
                self.files.new(),
                conversation_id=conversation["id"],
                member_id=self.scope.identity.member,
                action="chat",
                request_id=self.files.new()["id"],
                content_refs=content_refs,
                file_version_ids=attachments,
                context_revision=0,
                state="completed",
                usage=empty_usage(),
                persistability="content",
                created_at=message.created_at,
                updated_at=message.created_at,
                imported_role=message.role,
                imported_ordinal=ordinal,
            )
            self.files.put(
                "turn",
                turn,
                conversation["id"],
                private={"sources": refs, "imported": True},
            )
        self.scope.event("conversation_imported", self.project)
        return conversation

    def authorize(self, request: dict[str, Any]) -> None:
        if request["org_id"] != self.org or request["project_id"] != self.project:
            raise ProjectError(404, "not_found")
        self.files.get("conversation", request["conversation_id"])
        action = request.get("project_action", "chat")
        self.scope.authorize(
            "POST", ["conversations"] if action == "chat" else ["work-sessions"]
        )
        self.check_sources(request.get("file_version_ids", []))
        if action == "work":
            session = Work(self.scope).get(request["work_session_id"])
            if session["conversation_id"] != request["conversation_id"]:
                raise ProjectError(404, "not_found")
            if not set(request.get("file_version_ids", [])) <= {
                v["version_id"] for v in session["base_file_versions"]
            }:
                raise ProjectError(409, "selector_conflict")

    def check_sources(self, versions: list[str]) -> None:
        self.files.check_sources(versions)
        for identifier in versions:
            version = self.files.get("version", identifier)
            file = self.files.get("file", version["file_id"])
            Work(self.scope).folder(file["folder_id"])

    def sources(self, turn: dict[str, Any]) -> None:
        private = self.files.row("turn", turn["id"])["private"]
        self.check_sources(private["sources"])

    def turns(self, conversation: str) -> list[dict[str, Any]]:
        # The turns of a conversation are made from the same files.
        with self.files.reading():
            return self._turns(conversation)

    def _turns(self, conversation: str) -> list[dict[str, Any]]:
        self.files.get("conversation", conversation)
        result = []
        for turn in self.files.listing("turn", conversation):
            try:
                self.sources(turn)
                turn = self.recover_cancelled(turn)
                result.append(turn)
            except ProjectError as exc:
                if exc.status not in {403, 404, 409}:
                    raise
        return result

    def recover_cancelled(self, turn: dict[str, Any]) -> dict[str, Any]:
        # A disconnected request can lose its final HTTP callback. Only its
        # creator may reconcile it through the normal authorized finish boundary.
        if (
            turn["state"] != "running"
            or turn["action"] != "work"
            or turn["created_by_member_id"] != self.scope.identity.member
        ):
            return turn
        private = self.files.row("turn", turn["id"])["private"]
        session_id = private["request"]["work_session_id"]
        work = Work(self.scope)
        lease = work.lease(session_id)
        if (
            lease is None
            or not lease["data"].get("released")
            or lease["data"].get("reservation_id") != turn["request_id"]
        ):
            return turn
        session = work.get(session_id)
        if session["state"] != "cancelled":
            return turn
        return self.finish(
            dict(
                request_id=turn["request_id"],
                conversation_id=turn["conversation_id"],
                state="cancelled",
                content_refs=[],
                usage=session["usage"],
                error=ProjectError(
                    422, "invalid_request", "Work cancelled by request"
                ).body,
                awaits_reply=False,
            )
        )

    def context(
        self,
        conversation: str,
        query: str,
        selected: list[str],
        session: str | None = None,
    ) -> dict[str, Any]:
        with self.files.reading():
            return self._context(conversation, query, selected, session)

    def _context(
        self,
        conversation: str,
        query: str,
        selected: list[str],
        session: str | None,
    ) -> dict[str, Any]:
        self.files.get("conversation", conversation)
        self.check_sources(selected)
        instructions_file = self.files.get(
            "file", self.scope.project_data["instructions_file_id"]
        )
        self.check_sources([instructions_file["version_id"]])
        if session is not None:
            work = Work(self.scope).get(session)
            if work["conversation_id"] != conversation:
                raise ProjectError(404, "not_found")
        base = self.files.context()
        permitted_facts = []
        for fact in base["memory"]:
            try:
                self.check_sources(fact["source_file_version_ids"])
                permitted_facts.append(fact)
            except ProjectError as exc:
                if exc.status not in {403, 404, 409}:
                    raise
        base["memory"] = permitted_facts
        passages = ScopedProjectDocuments(self.files).sources()
        instructions = base["instructions"]
        passages = [
            p
            for p in passages
            if p["file_id"] != instructions["file_id"]
            and (not selected or p["version_id"] in selected)
        ]
        permitted = set()
        for version_id in {p["version_id"] for p in passages}:
            try:
                self.check_sources([version_id])
                permitted.add(version_id)
            except ProjectError as exc:
                if exc.status not in {403, 404, 409}:
                    raise
        passages = [p for p in passages if p["version_id"] in permitted]
        words = set(query.casefold().split())
        passages.sort(
            key=lambda p: (
                -len(words & set(p["text"].casefold().split())),
                p["chunk_id"],
            )
        )
        count = len(passages)
        all_characters = sum(len(p["text"]) for p in passages)
        from services.retrieval.project_memory_search import search
        from packages.project_memory import pinned

        passages, retrieved_memory = search(self.files, query, passages, base["memory"])
        retrievable = [v for v in base["memory"] if not pinned(v)]
        warnings: list[str] = []
        documents = ScopedProjectDocuments(self.files)
        versions = selected or [
            f["version_id"]
            for f in self.files.listing("file")
            if f["id"] != instructions["file_id"]
        ]
        for version_id in versions:
            try:
                self.check_sources([version_id])
            except ProjectError as exc:
                if exc.status not in {403, 404, 409}:
                    raise
                continue
            derived = documents.derived(version_id)
            if derived and "extraction" in derived:
                warnings.extend(
                    version_id + ": " + w
                    for w in derived["extraction"]["coverage"]["warnings"]
                )
        if count > len(passages):
            warnings.append(
                f"Context contains {len(passages)} of {count} indexed passages"
            )
        sources = [
            {k: p[k] for k in ("file_id", "version_id", "locator")} for p in passages
        ]
        from services.retrieval import project_lead, project_stages
        from services.retrieval.project_session_state import SessionStates

        states = SessionStates(self)
        history = states.eligible(conversation, session)
        snapshot = states.snapshot(history, session)
        return dict(
            privacy=self.scope.project_data.get("privacy", "standard"),
            instructions_version=instructions["version"],
            instructions_text=instructions["text"]
            + (project_stages.reference(self.files) if project_lead.enabled() else ""),
            memory_revision=base["memory_revision"],
            facts=sorted(
                [f for f in base["memory"] if pinned(f)], key=lambda f: f["id"]
            ),
            retrieved_memory=retrieved_memory,
            memory_index=[
                f"{v['id']} | {v['kind']} | {v['text'].splitlines()[0]} | {v['source']} | {v['observed_at']}"
                for v in retrievable
            ]
            if len(retrievable) <= 20
            else [],
            passages=passages,
            history=history,
            session_state=snapshot["session_state"],
            represented_turn_ids=snapshot["represented_turn_ids"],
            context_manifest=dict(
                sources=sources,
                policy_revision=base["policy_revision"],
                excluded_versions=[
                    v for v in selected if v not in {p["version_id"] for p in passages}
                ],
                coverage=dict(
                    complete=count <= 8 and not warnings,
                    selected_units=sum(len(p["text"]) for p in passages),
                    total_units=all_characters,
                    unit="characters",
                    warnings=warnings,
                ),
            ),
        )

    def state(
        self, turn: dict[str, Any], context: dict[str, Any], replay: bool
    ) -> dict[str, Any]:
        from packages.session_context import transport_context

        query = (
            "SELECT data FROM ("
            "SELECT seq,data FROM atlas_projects.transcript_progress "
            "WHERE org_id=%s AND project_id=%s AND turn_id=%s "
            "UNION ALL SELECT seq,data FROM atlas_projects.ledger_events "
            "WHERE org_id=%s AND project_id=%s AND data->>'request_id'=%s "
            "UNION ALL SELECT seq,data FROM atlas_projects.work_progress "
            "WHERE org_id=%s AND project_id=%s AND data->>'request_id'=%s"
            ") e ORDER BY seq"
        )
        if not replay:
            query += " LIMIT 100"
        rows = self.db.execute(
            query,
            (
                self.org,
                self.project,
                turn["id"],
                self.org,
                self.project,
                turn["request_id"],
                self.org,
                self.project,
                turn["request_id"],
            ),
        ).fetchall()
        events = [r["data"] for r in rows]
        truncated = False
        if replay:
            terminal = [
                event
                for event in events
                if event.get("type") in {"recap", "error"}
                and event.get("turn_id") == turn["id"]
            ]
            progress = [
                event
                for event in events
                if event.get("type") not in {"recap", "error"}
                or event.get("turn_id") != turn["id"]
            ]
            retained = terminal
            for event in reversed(progress):
                candidate = [event, *retained]
                if len(canonical(candidate)) > REPLAY_EVENT_LIMIT:
                    truncated = True
                    continue
                retained = candidate
            events = sorted(retained, key=lambda event: event["seq"])
        return dict(
            turn=turn,
            context=transport_context(context),
            replay=replay,
            events=events,
            last_event_seq=max((e["seq"] for e in events), default=0),
            **({"events_truncated": True} if truncated else {}),
        )

    def begin(self, data: dict[str, Any], key: str) -> tuple[int, Any]:
        request = dict(data["request"])
        request.setdefault("project_action", "chat")
        request.setdefault("file_version_ids", [])
        self.authorize(request)
        body = canonical(request)
        path = f"/internal/atlas/transcript/begin/{self.project}"
        prior = self.scope.replay("POST", path, key, body)
        if prior:
            turn = self.files.get("turn", prior[1]["id"])
            self.sources(turn)
            context = self.context(
                request["conversation_id"],
                request["messages"][0]["content"],
                request["file_version_ids"],
                request.get("work_session_id"),
            )
            return 200, self.state(turn, context, True)
        running = self.db.execute(
            "SELECT id FROM atlas_projects.resources WHERE org_id=%s AND project_id=%s AND kind='turn' AND parent_id=%s AND data->>'state'='running' LIMIT 1",
            (self.org, self.project, request["conversation_id"]),
        ).fetchone()
        if running is not None:
            raise ProjectError(
                409,
                "session_busy",
                "Conversation busy; retry after the running turn completes",
            )
        from packages.project_memory import explicit
        from services.retrieval.project_memory import create

        remembered = explicit(request["messages"][0]["content"])
        if remembered is not None:
            self.scope.authorize("POST", ["memory"])
            # The fact is the member's own typed words, not document content: the
            # project files the UI attaches to every turn do not make it a document
            # proposal. Model-proposed memory still waits for confirmation.
            fact: dict[str, Any] = dict(
                text=remembered,
                kind="fact",
                status="active",
                # Explicit user memory belongs in every turn's bounded prefix.
                pinned=True,
                source_refs=[],
            )
            provenance = dict(
                source_conversation_id=request["conversation_id"],
                source_turn_id=data["request_id"],
            )
            try:
                create(self.files, fact, provenance=provenance)
            except ProjectError as exc:
                # A full pin budget keeps the fact, unpinned, instead of failing the turn.
                if not fact["pinned"] or exc.status != 429:
                    raise
                create(self.files, dict(fact, pinned=False), provenance=provenance)
        context = self.context(
            request["conversation_id"],
            request["messages"][0]["content"],
            request["file_version_ids"],
            request.get("work_session_id"),
        )
        turn = dict(
            self.files.new(data["request_id"]),
            conversation_id=request["conversation_id"],
            member_id=self.scope.identity.member,
            action=request["project_action"],
            request_id=data["request_id"],
            content_refs=[
                dict(
                    kind="question",
                    text=request["messages"][0]["content"],
                    file_version_id=None,
                )
            ],
            file_version_ids=request["file_version_ids"],
            context_revision=context["memory_revision"],
            state="running",
            usage=empty_usage(),
            persistability="content",
        )
        sources = (
            set(request["file_version_ids"])
            | {p["version_id"] for p in context["passages"]}
            | {context["instructions_version"]}
        )
        if turn["action"] == "work":
            session = Work(self.scope).get(request["work_session_id"])
            sources.update(v["version_id"] for v in session["base_file_versions"])
        self.check_sources(sorted(sources))
        for fact in context["facts"] + context.get("retrieved_memory", []):
            sources.update(fact["source_file_version_ids"])
        for historical in context["history"]:
            sources.update(
                self.files.row("turn", historical["id"])["private"]["sources"]
            )
        reservation = min(0.10, self.scope.policy["quotas"]["per_turn"]["cost_eur"])
        private = dict(
            request=request,
            sources=sorted(sources),
            instructions_version=context["instructions_version"],
            policy_revision=self.scope.org["revision"],
            reservation=reservation,
            finish_digest=None,
        )
        self.files.put("turn", turn, request["conversation_id"], private=private)
        if turn["action"] == "chat":
            self.scope.reserve(
                turn["id"],
                dict(daily_model_eur=reservation, monthly_model_eur=reservation),
            )
            turn["usage"]["reserved_eur"] = reservation
            self.files.save(turn)
        conversation = self.files.get("conversation", request["conversation_id"])
        conversation["last_action"] = turn["action"]
        self.files.save(conversation)
        self.audit(
            turn,
            "context_selected",
            "succeeded",
            context["context_manifest"]["sources"],
        )
        self.scope.remember("POST", path, key, body, (201, {"id": turn["id"]}))
        return 201, self.state(turn, context, False)

    def bound(self, data: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        turn = self.files.get("turn", data["request_id"])
        if (
            turn["conversation_id"] != data["conversation_id"]
            or turn["created_by_member_id"] != self.scope.identity.member
        ):
            raise ProjectError(404, "not_found")
        private = self.files.row("turn", turn["id"])["private"]
        self.authorize(private["request"])
        self.sources(turn)
        return turn, private

    def audit(
        self, turn: dict[str, Any], kind: str, outcome: str, refs: list[dict[str, Any]]
    ) -> dict[str, Any]:
        return append(
            self.scope,
            kind=kind,
            request_id=turn["request_id"],
            actor=dict(
                kind="member", member_id=self.scope.identity.member, service=None
            ),
            resource_refs=refs,
            source=dict(kind="server", ref=None),
            destination=dict(kind="server", ref=None),
            byte_counts={k: 0 for k in BYTE_KEYS},
            outcome=outcome,
            conversation_id=turn["conversation_id"],
            transcript=True,
        )

    def progress(self, turn: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
        row = self.db.execute(
            "SELECT nextval(pg_get_serial_sequence('atlas_projects.ledger_events','seq')) AS seq"
        ).fetchone()
        assert row is not None
        event = dict(
            event,
            seq=row["seq"],
            org_id=self.org,
            project_id=self.project,
            request_id=turn["request_id"],
            turn_id=turn["id"],
        )
        self.db.execute(
            "INSERT INTO atlas_projects.transcript_progress VALUES(%s,%s,%s,%s,%s)",
            (self.org, self.project, turn["id"], event["seq"], Jsonb(event)),
        )
        return event

    def finish(self, data: dict[str, Any]) -> dict[str, Any]:
        turn, private = self.bound(data)
        digest = hashlib.sha256(canonical(data)).hexdigest()
        if private["finish_digest"]:
            if private["finish_digest"] != digest:
                raise ProjectError(409, "idempotency_conflict")
            return turn
        if turn["state"] != "running":
            raise ProjectError(409, "idempotency_conflict")
        for ref in data["content_refs"]:
            if ref["kind"] == "question":
                raise ProjectError(422, "invalid_request")
            if ref["file_version_id"]:
                self.check_sources([ref["file_version_id"]])
                private["sources"].append(ref["file_version_id"])
        usage = dict(data["usage"])
        terminal = data["state"]
        error = data["error"]
        refs = list(data["content_refs"])
        if turn["action"] == "chat":
            unknown = (
                data["state"] != "completed"
                or usage["unknown_eur"] > 0
                or usage["reserved_eur"] > 0
            )
            for resource in ("daily_model_eur", "monthly_model_eur"):
                self.scope.reconcile(
                    turn["id"], resource, None if unknown else usage["cost_eur"]
                )
            usage["reserved_eur"] = 0
            usage["unknown_eur"] = private["reservation"] if unknown else 0
        else:
            work = Work(self.scope)
            session_id = private["request"]["work_session_id"]
            lease = work.lease(session_id)
            bound = lease is not None and (
                str(lease["request_id"]) == turn["request_id"]
                or lease["data"].get("reservation_id") == turn["request_id"]
            )
            if data["state"] == "completed" and (
                not bound or not lease or not lease["data"].get("released")
            ):
                raise ProjectError(409, "session_busy")
            if bound:
                session = work.get(session_id)
                usage = dict(session["usage"])
                if session["state"] == "cancelled":
                    terminal = "cancelled"
                    error = ProjectError(
                        422, "invalid_request", "Work cancelled by request"
                    ).body
        stale = (
            self.scope.project_data["memory_revision"] != turn["context_revision"]
            or self.files.instructions()["version"] != private["instructions_version"]
            or self.scope.org["revision"] != private["policy_revision"]
        )
        if terminal in {"failed", "cancelled"}:
            error = (
                error or ProjectError(422, "invalid_request", "Turn " + terminal).body
            )
            reason = error["message"]
            if not any(reason in (ref.get("text") or "") for ref in refs):
                refs.append(dict(kind="answer", text=reason, file_version_id=None))
        turn.update(
            state="stale" if stale else terminal,
            usage=usage,
            content_refs=turn["content_refs"] + refs,
            **(dict(awaits_reply=True) if data["awaits_reply"] else {}),
        )
        self.files.save(turn)
        private["finish_digest"] = digest
        self.db.execute(
            "UPDATE atlas_projects.resources SET private=%s WHERE org_id=%s AND project_id=%s AND id=%s",
            (Jsonb(private), self.org, self.project, turn["id"]),
        )
        self.progress(
            turn,
            dict(
                version=1,
                session_id=private["request"].get("work_session_id"),
                type="recap" if terminal == "completed" else "error",
                status="completed" if terminal == "completed" else "failed",
                label="Turn " + terminal,
                tool=None,
                plan=[],
                approval_id=None,
                job_id=None,
                text=None,
                error=error,
                output={},
            ),
        )
        if any(
            ref["kind"] == "answer"
            and ref["text"] == "location used: approximate, this request"
            and ref["file_version_id"] is None
            for ref in data["content_refs"]
        ):
            append(
                self.scope,
                kind="location_used",
                request_id=turn["request_id"],
                actor=dict(
                    kind="member", member_id=self.scope.identity.member, service=None
                ),
                resource_refs=[],
                source=dict(
                    kind="device", ref="location used: approximate, this request"
                ),
                destination=dict(kind="connector", ref="OpenStreetMap"),
                byte_counts={k: 0 for k in BYTE_KEYS},
                outcome="succeeded",
                conversation_id=turn["conversation_id"],
                transcript=True,
            )
        self.scope.event("transcript_" + terminal, self.project)
        self.audit(
            turn,
            "context_selected",
            "succeeded" if terminal == "completed" else "failed",
            [],
        )
        return turn

    def events(
        self, data: dict[str, Any], *, state_update: bool = False
    ) -> dict[str, Any]:
        turn, private = self.bound(data)
        if turn["state"] != ("completed" if state_update else "running"):
            raise ProjectError(409, "session_busy")
        if state_update and not private.get("state_reservation"):
            raise ProjectError(409, "session_busy")
        session_id = private["request"].get("work_session_id")
        if session_id and not state_update:
            Work(self.scope).fence(
                dict(
                    session_id=session_id,
                    request_id=turn["request_id"],
                    generation=data.get("generation"),
                )
            )
        elif "generation" in data:
            raise ProjectError(422, "invalid_request")
        events = []
        for event in data["events"]:
            if (
                event["org_id"] != self.org
                or event["project_id"] != self.project
                or event["request_id"] != turn["request_id"]
                or event["session_id"] != session_id
                or event["approval_id"] is not None
            ):
                raise ProjectError(404, "not_found")
            if "kind" in event:
                if (
                    event["kind"] not in MODEL_KINDS
                    or event["conversation_id"] != turn["conversation_id"]
                    or event["audit_record"] is not None
                ):
                    raise ProjectError(422, "invalid_request")
                if event["actor"] != dict(
                    kind="member", member_id=self.scope.identity.member, service=None
                ):
                    raise ProjectError(404, "not_found")
                model = event["model_dispatch"]
                if state_update and (
                    model is None or model["purpose"] != "session_state"
                ):
                    raise ProjectError(422, "invalid_request")
                if (
                    model is None
                    or model["instructions_version"] != private["instructions_version"]
                    or model["memory_revision"] != turn["context_revision"]
                ):
                    raise ProjectError(422, "invalid_request")
                for source in event["resource_refs"] + model["sources"]:
                    version = self.files.get("version", source["version_id"])
                    if (
                        source["version_id"] not in private["sources"]
                        or version["file_id"] != source["file_id"]
                    ):
                        raise ProjectError(404, "not_found")
                fields = {
                    k: event[k]
                    for k in (
                        "kind",
                        "request_id",
                        "actor",
                        "resource_refs",
                        "source",
                        "destination",
                        "byte_counts",
                        "outcome",
                        "conversation_id",
                        "session_id",
                        "model_dispatch",
                        "event_id",
                    )
                }
                events.append(append(self.scope, **fields, transcript=True))
            else:
                if (
                    event["turn_id"] not in (None, turn["id"])
                    or event["type"] not in {"error", "recap", "limit", "honesty"}
                    or event["tool"] is not None
                    or event["job_id"] is not None
                    or event["plan"]
                ):
                    raise ProjectError(422, "invalid_request")
                events.append(self.progress(turn, event))
        return dict(events=events)
