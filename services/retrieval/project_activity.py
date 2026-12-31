"""What is happening in the projects of one member, read from the stored state.

One row per conversation that moved recently: its latest turn, that turn's last
recorded step, what waits for the member, its cost against its own ceiling. No
model takes part: `/status` shows these rows and the supervisor
(project_supervision.py) decides on them.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from services.retrieval.project_store import Scope

# Conversations untouched for longer than this are at rest.
WINDOW = timedelta(hours=24)
LIMIT = 200
# A turn records each model call and each tool. One that recorded nothing for
# this long is not moving, whatever its lease says.
STALL = timedelta(minutes=10)
# The error codes that name a ceiling (contracts/project-mode.openapi.yaml).
CEILINGS = frozenset({"budget_exceeded", "quota_exceeded", "rate_limit_exceeded"})
# A turn that measured this share of its own cost ceiling was stopped by it.
AT_CEILING = 0.95
# Turns that only read this state (slash_commands.py, Command.stored) are not
# work: the turn before them stays the conversation's latest.
READS = ["/schedule"]
READS_ANY = ["/status", "/connections"]

ROWS = r"""
WITH latest AS (
 SELECT DISTINCT ON (r.project_id,r.parent_id) r.project_id,r.parent_id,r.id,
 r.data-'content_refs' AS turn,
 r.private->'request'->>'work_session_id' AS session_id
 FROM atlas_projects.resources r
 CROSS JOIN LATERAL (SELECT btrim(translate(COALESCE(jsonb_path_query_first(r.data,
 '$.content_refs[*] ? (@.kind=="question").text')#>>'{}',''),E'\n\r\t','   ')) AS words) asked
 WHERE r.org_id=%(org)s AND r.kind='turn' AND r.data->>'deleted_at' IS NULL
 AND r.data->>'updated_at'>=%(since)s AND NOT r.private ? 'imported'
 AND NOT asked.words=ANY(%(reads)s) AND NOT split_part(asked.words,' ',1)=ANY(%(first)s)
 AND (%(project)s::uuid IS NULL OR r.project_id=%(project)s::uuid)
 ORDER BY r.project_id,r.parent_id,r.data->>'created_at' DESC,r.id)
SELECT l.*,p.data->>'name' AS project_name,c.data->>'title' AS title,
 s.data->'usage' AS usage,s.data->'effective_limits' AS limits,s.data->'plan' AS plan,
 s.private ? 'scheduled_task_id' AS scheduled
FROM latest l
JOIN atlas_projects.projects p ON p.org_id=%(org)s AND p.id=l.project_id
JOIN atlas_projects.resources c ON c.org_id=%(org)s AND c.project_id=l.project_id
 AND c.kind='conversation' AND c.id=l.parent_id AND c.data->>'deleted_at' IS NULL
LEFT JOIN atlas_projects.resources s ON s.org_id=%(org)s AND s.project_id=l.project_id
 AND s.kind='work_session' AND s.id::text=l.session_id
WHERE l.turn->>'member_id'=%(member)s
ORDER BY l.turn->>'updated_at' DESC LIMIT %(limit)s
"""

WAITING = """
SELECT a.project_id,a.data->>'id' AS id,a.data->>'expires_at' AS expires_at,
 a.data->>'action_kind' AS kind,s.data->>'conversation_id' AS conversation_id
FROM atlas_projects.file_approvals a
JOIN atlas_projects.resources s ON s.org_id=a.org_id AND s.project_id=a.project_id
 AND s.kind='work_session' AND s.id::text=a.data->>'session_id'
WHERE a.org_id=%(org)s AND a.consumed_at IS NULL AND a.data->>'decision'='pending'
AND a.data->>'approver_member_id'=%(member)s AND a.data->>'expires_at'>%(now)s
AND (%(project)s::uuid IS NULL OR a.project_id=%(project)s::uuid)
ORDER BY a.data->>'created_at',a.id
"""


def clock() -> datetime:
    return datetime.now(timezone.utc)


def moment(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def situation(row: dict[str, Any], now: datetime) -> str:
    """moving, waiting, stalled, finished, stopped, over_budget or failed."""
    if row["waiting"]:
        return "waiting"
    if row["state"] == "running":
        seen = moment(row["progress_at"])
        return "stalled" if seen is not None and now - seen > STALL else "moving"
    if row["state"] == "cancelled":
        return "stopped"
    if row["state"] != "failed":
        return "finished"
    ceiling = float(row["cap_eur"] or 0)
    if row["error"] in CEILINGS or (
        ceiling > 0 and float(row["cost_eur"]) >= AT_CEILING * ceiling
    ):
        return "over_budget"
    return "failed"


def activity(
    scope: Scope, now: datetime | None = None, window: timedelta = WINDOW
) -> list[dict[str, Any]]:
    """The conversations of this member that moved, latest first.

    Without a selected project, every project the member may read: the row
    policies apply their grants (as for the organization's scheduled tasks).
    """
    now = now or clock()
    values = dict(
        org=scope.identity.org,
        member=scope.identity.member,
        project=scope.project_id if scope.project is not None else None,
        since=(now - window).isoformat(),
        now=now.isoformat(),
        limit=LIMIT,
        reads=READS,
        first=READS_ANY,
    )
    rows = scope.db.execute(ROWS, values).fetchall()
    waiting: dict[str, list[dict[str, Any]]] = {}
    for item in scope.db.execute(WAITING, values).fetchall():
        waiting.setdefault(str(item["conversation_id"]), []).append(
            dict(id=item["id"], kind=item["kind"], expires_at=item["expires_at"])
        )
    return [row_view(scope, row, waiting, now) for row in rows]


def row_view(
    scope: Scope,
    row: dict[str, Any],
    waiting: dict[str, list[dict[str, Any]]],
    now: datetime,
) -> dict[str, Any]:
    turn, conversation = row["turn"], str(row["parent_id"])
    usage = row["usage"] or turn.get("usage") or {}
    plan = [item for item in row["plan"] or [] if isinstance(item, dict)]
    place = (scope.identity.org, row["project_id"])
    # limited: a ceiling of the turn itself stopped it, and its error measures it.
    progress, error, limited = turn["updated_at"], None, False
    if turn["state"] == "running":
        step = scope.db.execute(
            "SELECT data->>'timestamp' AS at FROM atlas_projects.ledger_events WHERE org_id=%s AND project_id=%s AND data->>'request_id'=%s ORDER BY seq DESC LIMIT 1",
            (*place, turn["request_id"]),
        ).fetchone()
        progress = max(turn["created_at"], step["at"] or "") if step else progress
    elif turn["state"] == "failed":
        ended = scope.db.execute(
            "SELECT data->'error'->>'error' AS code,data->'error'->'measurements' AS measured FROM atlas_projects.transcript_progress WHERE org_id=%s AND project_id=%s AND turn_id=%s AND data->>'type'='error' ORDER BY seq DESC LIMIT 1",
            (*place, row["id"]),
        ).fetchone()
        # A turn whose process disappeared left no error of its own.
        error = ended["code"] if ended else "interrupted"
        limited = bool(ended and ended["measured"])
    value = dict(
        project_id=str(row["project_id"]),
        project_name=row["project_name"],
        conversation_id=conversation,
        title=row["title"],
        turn_id=str(row["id"]),
        state=turn["state"],
        scheduled=bool(row["scheduled"]),
        started_at=turn["created_at"],
        updated_at=turn["updated_at"],
        progress_at=progress,
        error=error,
        limited=limited,
        waiting=waiting.get(conversation, []),
        # The turn ended on a question or a plan (waits_for_person.py): said to
        # the person; the supervisor still reads how it ended.
        awaits_reply=turn["state"] == "completed" and bool(turn.get("awaits_reply")),
        steps_done=sum(item.get("status") == "completed" for item in plan),
        steps_total=len(plan),
        cost_eur=float(usage.get("cost_eur") or 0),
        cap_eur=(row["limits"] or {}).get("cost_eur"),
    )
    value["situation"] = situation(value, now)
    return value
