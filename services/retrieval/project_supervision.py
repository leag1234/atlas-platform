"""The permanent supervisor: one per person, over the projects they chose.

A plain program reads what is already stored (project_activity.py) and decides
from it. Nothing moved: nothing is called and nothing is written. It may tell
the person, start a stopped turn again, or answer an agent whose question the
person's own words already settle. It approves nothing, changes no right, and
raises no ceiling: its turns run as the person's own, under the same limits.

A model is asked one bounded question (services/orchestrator/project_supervisor.py)
only when a turn has just ended, once per turn, to say how it ended. What it
writes is shown to the person and is never sent to an agent: an agent receives
a fixed sentence, with the person's own request or a passage of it. The one
exception is a project the person asked to be led to its end (project_lead.py):
its author is sent what a reader proved wrong in the files it delivered.
"""

from __future__ import annotations

import logging
import os
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID, uuid4

import psycopg
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from services.retrieval import project_lead, project_stages
from services.retrieval.project_activity import activity, clock, moment
from services.retrieval.project_files import ProjectFiles
from services.retrieval.project_identity import Identity, ProjectError
from services.retrieval.project_store import Scope, ScopedProjects
from services.retrieval.project_work import Work

# The person may be about to answer themselves.
SETTLE = timedelta(minutes=3)
# A turn being started is not looked at again before it had time to appear.
HOLD = timedelta(minutes=2)
# "Two relaunches without success, then an alert" (owner proposal, 2026-12-31).
RELAUNCHES = 2
ANSWERS = 2
# What a led project could not start (the day's ceiling, a provider that does not
# answer) is tried again after this long, then twice as long, up to the longest wait:
# a month of tries, so that a monthly ceiling has started anew.
WAIT, LONGEST_WAIT = timedelta(minutes=10), timedelta(hours=6)
WAITS = 125
TURNS_PER_DAY = 10
EVENT_EUR = Decimal("0.01")
DAY_EUR = Decimal("0.10")
# What the journal keeps of an entry: all the points of a review fit.
DETAIL_CHARACTERS = 8000
JOURNAL = 100
# Model questions started in one pass; the others wait for the next minute.
JOBS = 5
# Failures that say nothing against the request: trying again can succeed.
RETRYABLE = frozenset(
    {"interrupted", "provider_failure", "provider_timeout", "dependency_unavailable"}
)

Locale = Literal["en", "fr", "de", "es", "it"]
VERDICTS = Literal["done", "unfinished", "question", "drift", "unknown"]

# What an agent is sent: the person's request, or a passage of it, and nothing
# a model wrote.
AGAIN: dict[str, str] = {
    "en": "{words}\n\n(This request stopped before the end. Look at what is already done, do not do it twice, and finish it.)",
    "fr": "{words}\n\n(Cette demande s’est arrêtée avant la fin. Regarde ce qui est déjà fait, ne le refais pas, et termine-la.)",
    "de": "{words}\n\n(Diese Anfrage wurde vor dem Ende unterbrochen. Sieh nach, was schon erledigt ist, mache es nicht noch einmal, und schließe sie ab.)",
    "es": "{words}\n\n(Esta petición se detuvo antes del final. Mira lo que ya está hecho, no lo repitas y termínala.)",
    "it": "{words}\n\n(Questa richiesta si è fermata prima della fine. Guarda che cosa è già stato fatto, non rifarlo, e portala a termine.)",
}
SETTLED: dict[str, str] = {
    "en": "My instructions already say: “{words}”. Follow that and continue.",
    "fr": "Mes consignes le disent déjà : « {words} ». Suis-les et continue.",
    "de": "Meine Vorgaben sagen es bereits: „{words}“. Halte dich daran und mach weiter.",
    "es": "Mis instrucciones ya lo dicen: «{words}». Síguelas y continúa.",
    "it": "Le mie istruzioni lo dicono già: «{words}». Seguile e continua.",
}

# The code stored with a work turn that ended without a result.
ENDED_SHORT = "invalid_request"

log = logging.getLogger(__name__)


def enabled() -> bool:
    return os.environ.get("ATLAS_SUPERVISOR") == "1"


class Switch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool
    # None: every project of the person, except those switched by themselves.
    project_id: UUID | None = None
    # Led to its end (project_lead.py): said for one project, never for all.
    lead: bool = False
    locale: Locale = "en"


class Judged(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_id: UUID
    turn_id: UUID
    verdict: VERDICTS
    basis: str = Field(default="", max_length=2000)
    note: str = Field(default="", max_length=2000)
    cost_eur: float = Field(default=0, ge=0, allow_inf_nan=False)


class Launched(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_id: UUID
    turn_id: UUID
    reason: str = Field(max_length=100)


@dataclass(frozen=True)
class Step:
    """What to do about one conversation: tell, relaunch or judge."""

    act: Literal["tell", "relaunch", "judge"]
    state: str
    # Told once per key.
    key: str


def decide(
    row: dict[str, Any], kept: dict[str, Any], now: datetime, led: bool = False
) -> Step | None:
    """The one next step for a conversation, from stored facts alone."""
    kind, turn = row["situation"], row["turn_id"]
    if kind == "waiting":
        for item in row["waiting"]:
            if item["id"] not in kept["told"]:
                return Step("tell", "waiting", item["id"])
        return None
    held = moment(kept.get("hold_until"))
    key = kind + ":" + turn
    if kept["turns"] and not (held and now < held):
        # A turn claimed and never seen: its process stopped before it began.
        last = "started:" + kept["turns"][-1]
        if kept["turns"][-1] != turn and last not in kept["told"]:
            return Step("tell", "not_started", last)
    if kind in {"moving", "stopped"} or key in kept["told"] or (held and now < held):
        return None
    if kind == "stalled" or kind == "over_budget" and not led:
        return Step("tell", kind, key)
    if led and (kind == "over_budget" or kind == "failed" and row["limited"]):
        # The turn's own ceiling, not the project's: the work goes on in another.
        again = kept["relaunches"] < RELAUNCHES
        return Step("relaunch" if again else "tell", kind, key)
    # A work turn that ended by itself without a result, as its author's own report
    # or its checks say (project_transcript.work_error), is not a breakdown: someone
    # looks at where the product stands, and the work goes on from there.
    stopped = led and kind == "failed" and row["error"] == ENDED_SHORT
    if kind == "failed" and not stopped:
        again = (
            not row["scheduled"]
            and row["error"] in RETRYABLE
            and kept["relaunches"] < RELAUNCHES
        )
        return Step("relaunch" if again else "tell", kind, key)
    ended = moment(row["updated_at"])
    # Nobody is about to answer a turn the supervisor itself started.
    settle = timedelta(0) if led and turn in kept["turns"] else SETTLE
    if row["scheduled"] or ended is None or now - ended < settle:
        return None
    return Step("judge", kind, key)


def fresh(turn: str) -> dict[str, Any]:
    """The record of a conversation since the person's own last message."""
    return dict(
        root=turn, turns=[], relaunches=0, answers=0, told=[], lead=project_lead.fresh()
    )


def quoted(passage: str, *texts: str) -> str:
    """The passage when it is word for word in one of the texts, else nothing."""
    words = " ".join(passage.split())
    if not 2 <= len(words.split()) or len(words) > 400:
        return ""
    return words if any(words in " ".join(text.split()) for text in texts) else ""


class Supervision:
    """One person's row, in a transaction with no selected project."""

    def __init__(self, scope: Scope) -> None:
        if scope.project is not None:
            raise ProjectError(404, "not_found")
        self.scope, self.db = scope, scope.db
        self.place = (scope.identity.org, scope.identity.member)
        # The project whose file is to say which stages hold, once a review is read.
        self.held: tuple[str, list[str]] | None = None
        row = self.db.execute(
            "SELECT record FROM atlas_projects.supervisors WHERE org_id=%s AND member_id=%s",
            self.place,
        ).fetchone()
        self.record: dict[str, Any] = dict(
            everywhere=False,
            projects={},
            leads={},
            # Of each project seen through, the stages someone else tried.
            held={},
            since={},
            locale="en",
            day="",
            spent_eur=0.0,
            turns=0,
            followed={},
            journal=[],
        ) | (row["record"] if row else {})

    def follows(self, project: str) -> bool:
        own = self.record["projects"].get(project)
        return bool(self.record["everywhere"] if own is None else own)

    def leads(self, project: str) -> bool:
        return (
            project_lead.enabled()
            and bool(self.record["leads"].get(project))
            and self.follows(project)
        )

    @property
    def on(self) -> bool:
        return bool(self.record["everywhere"] or any(self.record["projects"].values()))

    def save(self) -> None:
        # What a deleted or withdrawn conversation left here goes with it.
        journal = self.record["journal"]
        known = self.names({entry["conversation_id"] for entry in journal})
        self.record["journal"] = [
            entry for entry in journal if entry["conversation_id"] in known
        ][-JOURNAL:]
        self.db.execute(
            "INSERT INTO atlas_projects.supervisors(org_id,member_id,enabled,record) VALUES(%s,%s,%s,%s) "
            "ON CONFLICT(org_id,member_id) DO UPDATE SET enabled=EXCLUDED.enabled,record=EXCLUDED.record",
            (*self.place, self.on, Jsonb(self.record)),
        )

    def names(self, conversations: set[str]) -> dict[str, tuple[str, str]]:
        """(title, project name) of those the person can still read."""
        if not conversations:
            return {}
        rows = self.db.execute(
            "SELECT c.id,c.data->>'title' AS title,p.data->>'name' AS name FROM atlas_projects.resources c "
            "JOIN atlas_projects.projects p ON p.org_id=c.org_id AND p.id=c.project_id "
            "WHERE c.org_id=%s AND c.kind='conversation' AND c.id=ANY(%s::uuid[]) AND c.data->>'deleted_at' IS NULL",
            (self.place[0], sorted(conversations)),
        ).fetchall()
        return {str(row["id"]): (row["title"], row["name"]) for row in rows}

    def switch(self, data: Switch) -> None:
        now = clock().isoformat()
        self.record["locale"] = data.locale
        if data.project_id is None:
            # The general switch is the last word on every project.
            self.record.update(everywhere=data.enabled, projects={}, leads={}, since={})
            self.record["since"][""] = now
        else:
            project = str(data.project_id)
            if not self.db.execute(
                "SELECT 1 FROM atlas_projects.projects WHERE org_id=%s AND id=%s",
                (self.place[0], project),
            ).fetchone():
                raise ProjectError(404, "not_found")
            self.record["projects"][project] = data.enabled
            self.record["leads"][project] = data.enabled and data.lead
            self.record["since"][project] = now
        self.save()

    def read(self) -> None:
        for entry in self.record["journal"]:
            entry["read"] = True
        self.save()

    def note(
        self,
        row: dict[str, Any],
        kind: str,
        state: str,
        detail: str = "",
        turn: str = "",
        cost: float = 0,
    ) -> None:
        """One line of the journal; only what is said to the person is unread."""
        self.record["journal"].append(
            dict(
                id=str(uuid4()),
                at=clock().isoformat(),
                project_id=row["project_id"],
                conversation_id=row["conversation_id"],
                turn_id=turn or row["turn_id"],
                kind=kind,
                state=state,
                detail=detail[:DETAIL_CHARACTERS],
                cost_eur=cost,
                read=kind != "tell",
            )
        )

    def view(self) -> dict[str, Any]:
        """The page: switches, what moves, and the journal, latest first."""
        journal = self.record["journal"]
        names = self.names({entry["conversation_id"] for entry in journal})
        projects = self.db.execute(
            "SELECT id,data->>'name' AS name FROM atlas_projects.projects WHERE org_id=%s ORDER BY lower(data->>'name'),id",
            (self.place[0],),
        ).fetchall()
        shown = [
            dict(
                entry,
                title=names[entry["conversation_id"]][0],
                project_name=names[entry["conversation_id"]][1],
            )
            for entry in reversed(journal)
            if entry["conversation_id"] in names
        ]
        return dict(
            everywhere=self.record["everywhere"],
            on=self.on,
            projects=[
                dict(
                    id=str(row["id"]),
                    name=row["name"],
                    enabled=self.follows(str(row["id"])),
                    # None: this installation does not lead projects.
                    lead=self.leads(str(row["id"])) if project_lead.enabled() else None,
                )
                for row in projects
            ],
            activity=[
                row
                for row in activity(self.scope)
                if self.follows(row["project_id"]) and row["situation"] != "stopped"
            ]
            if self.on
            else [],
            journal=shown,
            unread=sum(not entry["read"] for entry in shown),
            spent_eur=self.record["spent_eur"]
            if self.record["day"] == clock().date().isoformat()
            else 0,
            day_eur=float(DAY_EUR),
        )

    def summary(self) -> dict[str, Any]:
        return dict(
            on=self.on,
            unread=sum(not entry["read"] for entry in self.record["journal"]),
        )

    def day(self, now: datetime) -> None:
        if self.record["day"] != now.date().isoformat():
            self.record.update(day=now.date().isoformat(), spent_eur=0.0, turns=0)

    def followed(self, row: dict[str, Any]) -> dict[str, Any]:
        kept: dict[str, Any] | None = self.record["followed"].get(
            row["conversation_id"]
        )
        if kept is None or row["turn_id"] not in {kept["root"], *kept["turns"]}:
            # The person wrote: what was counted before is over. The turns that
            # were not theirs stay known, and what they were asked to change.
            stays = {name: (kept or {}).get(name, []) for name in ("own", "asked")}
            kept = dict(fresh(row["turn_id"]), **stays)
        return {"own": [], "asked": [], "lead": project_lead.fresh(), **kept}

    def later(
        self, row: dict[str, Any], kept: dict[str, Any], due: dict[str, Any], why: str
    ) -> bool:
        """What could not start, and cost next to nothing, is tried again by itself:
        a project of several weeks stopped for good on the first day whose ceiling
        was met. The person is told the first time; False once waiting is no use."""
        waits = kept.get("waits", 0)
        if waits >= WAITS or not self.leads(row["project_id"]):
            return False
        # Six doublings are past the longest wait.
        wait = min(WAIT * 2 ** min(waits, 6), LONGEST_WAIT)
        kept["waits"] = waits + 1
        kept["due"] = dict(due, turn_id=row["turn_id"], at=(clock() + wait).isoformat())
        if not waits:
            self.note(row, "tell", "later", why)
        return True

    def again(self, row: dict[str, Any], kept: dict[str, Any]) -> dict[str, Any] | None:
        """The job that was lost or put off, as it is today."""
        due = kept.pop("due")
        if not self.leads(row["project_id"]):
            return None
        if due["job"] == "review":
            return self.look(row, kept)
        if due["job"] != "turn":
            return None
        if due["kind"] in {"answer", "relaunch"}:
            # It was counted, and did not take place.
            kept["answers" if due["kind"] == "answer" else "relaunches"] = 0
        for name in ("turns", "own"):
            # The turn that never began: kept, a few of them hid the one that did,
            # which was then taken for a message of the person.
            if kept[name] and kept[name][-1] != row["turn_id"]:
                kept[name].pop()
        quiet = "at" in due  # Said the first time.
        launched = self.launch(row, kept, due["kind"], due["words"], quiet)
        if launched is None:
            self.note(row, "tell", "spent", due["words"])
        return launched

    def launch(
        self,
        row: dict[str, Any],
        kept: dict[str, Any],
        kind: str,
        words: str = "",
        quiet: bool = False,
    ) -> dict[str, Any] | None:
        """Claim one turn, counted before it starts; None once a bound is met."""
        led = self.leads(row["project_id"])
        if led and Decimal(str(kept["lead"]["eur"])) >= project_lead.ceiling():
            return None
        if not led and self.record["turns"] >= TURNS_PER_DAY:
            return None
        if kind in {"answer", "relaunch"}:
            counter = "answers" if kind == "answer" else "relaunches"
            if kept[counter] >= (ANSWERS if kind == "answer" else RELAUNCHES):
                return None
            kept[counter] += 1
        turn = str(uuid4())
        kept["turns"] = [*kept["turns"], turn][-(RELAUNCHES + ANSWERS) :]
        kept["own"] = [*kept["own"], turn][-project_lead.OWN_TURNS :]
        kept["hold_until"] = (clock() + HOLD).isoformat()
        self.record["turns"] += 1
        if led:
            # Until the turn is seen: it takes the place of this one.
            kept["due"] = dict(
                job="turn", turn_id=row["turn_id"], kind=kind, words=words
            )
        if not quiet:
            self.note(row, kind, row["situation"], words or row["error"] or "", turn)
        return dict(
            job="turn",
            kind=kind,
            project_id=row["project_id"],
            conversation_id=row["conversation_id"],
            after=row["turn_id"],
            led=led,
            root=kept["root"],
            turn_id=turn,
            words=words,
            locale=self.record["locale"],
        )

    def sweep(self, now: datetime, started: bool = False) -> list[dict[str, Any]]:
        """One pass over the person's conversations: what needs a model or a turn.
        started: the service that does the jobs has just started, so that the ones
        it was given before are lost; they are given again."""
        self.day(now)
        # Compared by value: the database does not keep the order of the keys.
        before = deepcopy(self.record)
        jobs: list[dict[str, Any]] = []
        alive = {}
        for row in activity(self.scope, now):
            conversation = row["conversation_id"]
            if not self.follows(row["project_id"]):
                continue
            kept = self.followed(row)
            alive[conversation] = kept
            since = self.record["since"].get(row["project_id"]) or self.record[
                "since"
            ].get("", "")
            # Ended before the person switched it on: theirs, already seen.
            if row["state"] != "running" and not row["waiting"]:
                ended, start = moment(row["updated_at"]), moment(since)
                if ended and start and ended < start:
                    continue
            led = self.leads(row["project_id"])
            due = kept.get("due")
            if due and due["turn_id"] != row["turn_id"]:
                kept.pop("due")
            elif due and row["state"] != "running" and not row["waiting"]:
                if (at := moment(due.get("at"))) and now < at:
                    continue
                if at or started:
                    told = [key for key in kept["told"] if key != due.get("key")]
                    kept["told"] = told
                    if (job := self.again(row, kept)) is not None:
                        jobs.append(job)
                        continue
            step = decide(row, kept, now, led)
            if step is None:
                continue
            if led and step.act != "judge" and row["situation"] != "waiting":
                self.counted(row, kept)
            if step.act == "judge":
                if len(jobs) >= JOBS:
                    continue
                spent = Decimal(str(self.record["spent_eur"]))
                if not led and spent + EVENT_EUR > DAY_EUR:
                    # Asked tomorrow. A led project has its own amount.
                    continue
                kept["told"].append(step.key)
                kept["due"] = dict(job="judge", turn_id=row["turn_id"], key=step.key)
                jobs.append(
                    dict(
                        job="judge",
                        project_id=row["project_id"],
                        conversation_id=conversation,
                        turn_id=row["turn_id"],
                        root=kept["root"],
                        led=led,
                        locale=self.record["locale"],
                        budget_eur=float(EVENT_EUR),
                    )
                )
                continue
            kept["told"].append(step.key)
            launched = (
                self.launch(row, kept, "relaunch") if step.act == "relaunch" else None
            )
            if launched:
                jobs.append(launched)
            elif not (
                led
                and row["situation"] in {"over_budget", "failed"}
                and row["cost_eur"] < EVENT_EUR
                and (row["situation"] == "over_budget" or row["error"] in RETRYABLE)
                and self.later(
                    row,
                    kept,
                    dict(job="turn", kind="relaunch", words=""),
                    row["error"] or "",
                )
            ):
                self.note(row, "tell", step.state, row["error"] or "")
        self.record["followed"] = {
            key: dict(kept, told=kept["told"][-20:]) for key, kept in alive.items()
        }
        if self.record != before:
            self.save()
        return jobs

    def counted(self, row: dict[str, Any], kept: dict[str, Any]) -> None:
        """An ended turn of a led project: its cost, and whether it moved."""
        lead = kept["lead"]
        lead["eur"] = float(Decimal(str(lead["eur"])) + Decimal(str(row["cost_eur"])))
        if row["steps_done"]:
            # Work was done: what stopped it now is not what stopped it before.
            kept["relaunches"] = 0
            kept.pop("waits", None)

    def current(self, conversation: str, turn: str) -> dict[str, Any] | None:
        """The conversation's row while this turn is still its latest."""
        return next(
            (
                row
                for row in activity(self.scope)
                if row["conversation_id"] == conversation
                and row["turn_id"] == turn
                and self.follows(row["project_id"])
            ),
            None,
        )

    def judged(self, data: Judged, *texts: str) -> dict[str, Any] | None:
        """Record how a turn ended; a turn to start when one is due."""
        self.day(clock())
        self.record["spent_eur"] = float(
            Decimal(str(self.record["spent_eur"])) + Decimal(str(data.cost_eur))
        )
        row = self.current(str(data.conversation_id), str(data.turn_id))
        kept = self.record["followed"].get(str(data.conversation_id))
        launched = None
        self.done(kept, data.turn_id)
        if row is not None and kept is not None and row["state"] != "running":
            led = self.leads(row["project_id"])
            if led:
                self.counted(row, kept)
            if data.verdict == "question":
                words = quoted(data.basis, *texts)
                launched = self.launch(row, kept, "answer", words) if words else None
            if launched is None and led:
                # Used by someone else whatever its author says of it: an honest
                # "not verified" had it started again and never tried. A question
                # is told to the person; what can go on without the answer does.
                launched = self.look(row, kept)
            elif launched is None and data.verdict == "unfinished":
                launched = self.launch(row, kept, "relaunch")
            short = data.verdict in {"unfinished", "drift"}
            if short and launched is not None and launched["job"] == "review":
                pass  # Said by what the review leads to.
            elif launched is None or launched["job"] == "review":
                quiet = data.verdict in {"done", "unknown"}
                self.note(
                    row,
                    "checked" if quiet else "tell",
                    data.verdict,
                    data.note,
                    cost=data.cost_eur,
                )
            else:
                self.record["journal"][-1]["cost_eur"] = data.cost_eur
        self.save()
        return launched

    def nothing_delivered(self, data: Judged) -> dict[str, Any] | None:
        """There was nothing to use: work that stopped short starts again."""
        row = self.current(str(data.conversation_id), str(data.turn_id))
        kept = self.record["followed"].get(str(data.conversation_id))
        if self.done(kept, data.turn_id):
            self.save()
        if row is None or kept is None or data.verdict not in {"unfinished", "drift"}:
            return None
        launched = None
        if data.verdict == "unfinished":
            launched = self.launch(row, kept, "relaunch")
        if launched is None:
            self.note(row, "tell", data.verdict, data.note)
        self.save()
        return launched

    def look(self, row: dict[str, Any], kept: dict[str, Any]) -> dict[str, Any]:
        """A review of what the conversation delivered: the points still open are
        tried again, or the files are looked at as new."""
        kept["due"] = dict(job="review", turn_id=row["turn_id"])
        return dict(
            job="review",
            project_id=row["project_id"],
            conversation_id=row["conversation_id"],
            turn_id=row["turn_id"],
            own=kept["own"],
            known=kept["lead"]["open"],
            # What is still open was asked for too, but is not done yet.
            asked=[
                item
                for item in kept.get("asked", [])
                if item["what"] not in {point["what"] for point in kept["lead"]["open"]}
            ],
            held=self.record["held"].get(row["project_id"], []),
            locale=self.record["locale"],
            budget_eur=float(project_lead.REVIEW_EUR),
        )

    @staticmethod
    def done(kept: dict[str, Any] | None, turn: UUID) -> bool:
        """The job given for this turn came back; whether one was awaited."""
        if kept is None or (kept.get("due") or {}).get("turn_id") != str(turn):
            return False
        del kept["due"]
        return True

    def reviewed(self, data: project_lead.Reviewed) -> dict[str, Any] | None:
        """What a review leads to: a correction, another look, or the person."""
        row = self.current(str(data.conversation_id), str(data.turn_id))
        kept = self.record["followed"].get(str(data.conversation_id))
        self.done(kept, data.turn_id)
        launched = None
        if (
            row is not None
            and kept is not None
            and row["state"] != "running"
            and self.leads(row["project_id"])
        ):
            step, points = project_lead.next_step(kept["lead"], data)
            words = project_lead.listed(points, self.record["locale"])
            if step == "ready" and data.stage:
                held = self.record["held"].setdefault(row["project_id"], [])
                held.append(data.stage)
                self.held = (row["project_id"], list(held))
                if data.following:
                    kept["lead"]["clean"] = 0
                    launched = self.launch(row, kept, "stage", data.following)
                    if launched is None:
                        step, words = "spent", data.following
            if data.completed:
                kept.pop("waits", None)
            elif (
                not data.cost_eur
                and data.reason != project_lead.NEVER
                and self.later(row, kept, dict(job="review"), data.reason)
            ):
                self.save()
                return None
            if step == "look":
                launched = self.look(row, kept)
            elif step == "correct":
                launched = self.launch(row, kept, "correct", words)
                kept["asked"] = project_lead.asked(kept.get("asked", []), points)
                step = "spent" if launched is None else step
            if launched is None:
                self.note(row, "tell", step, words or data.reason, cost=data.cost_eur)
        self.save()
        return launched

    def failed(self, data: Launched) -> None:
        """A turn that could not start or was refused: said once; retried later in a
        led project only."""
        conversation = str(data.conversation_id)
        kept = self.record["followed"].get(conversation)
        if kept is None or str(data.turn_id) not in kept["turns"]:
            raise ProjectError(404, "not_found")
        if self.db.execute(
            "SELECT 1 FROM atlas_projects.resources WHERE org_id=%s AND kind='turn' AND id=%s",
            (self.place[0], str(data.turn_id)),
        ).fetchone():
            # It began: how it ended is in the transcript, for the next pass.
            return
        row = next(
            (r for r in activity(self.scope) if r["conversation_id"] == conversation),
            None,
        )
        due = kept.get("due") or {}
        if (
            row is not None
            and due.get("job") == "turn"
            and due["turn_id"] == row["turn_id"]
            and self.later(row, kept, due, data.reason)
        ):
            pass
        elif row is not None:
            kept.pop("due", None)
            kept["told"].append("started:" + str(data.turn_id))
            self.note(row, "tell", "not_started", data.reason, str(data.turn_id))
        self.save()


def question_of(files: ProjectFiles, turn: str) -> str:
    return "\n".join(
        str(ref["text"])
        for ref in files.get("turn", turn)["content_refs"]
        if ref["kind"] == "question"
    )


def stopped_request(files: ProjectFiles, turn: str) -> str:
    """What the turn that stopped was asked. It may have been a correction or a
    stage: with the first request in its place, what it had to do was lost, and
    the history holds the completed turns only."""
    asked = question_of(files, turn)
    for again in AGAIN.values():
        asked = asked.removesuffix(again.format(words=""))
    return asked


def material(scope: Scope, job: dict[str, Any]) -> dict[str, Any]:
    """What one judgement reads, from the project itself."""
    files = ProjectFiles(scope)
    turn = files.get("turn", job["turn_id"])
    return dict(
        request=question_of(files, job["root"]),
        instructions=str(files.instructions()["text"]),
        answer="\n".join(
            str(ref["text"]) for ref in turn["content_refs"] if ref["kind"] == "answer"
        ),
        privacy=scope.project_data.get("privacy", "standard"),
    )


# What the words of a claimed turn are sent as; an answer's are the person's own.
SENT = {"correct": project_lead.CORRECT, "stage": project_stages.NEXT}


def prepared(scope: Scope, job: dict[str, Any]) -> dict[str, Any] | None:
    """A claimed turn made ready to run, or None when the person came first."""
    files = ProjectFiles(scope)
    latest = scope.db.execute(
        "SELECT id FROM atlas_projects.resources WHERE org_id=%s AND project_id=%s AND kind='turn' AND parent_id=%s ORDER BY data->>'created_at' DESC,id LIMIT 1",
        (scope.identity.org, scope.project_id, job["conversation_id"]),
    ).fetchone()
    if latest is None or str(latest["id"]) != job["after"]:
        return None
    if job["led"]:
        # It goes on from what the turn before wrote, not from the file it had.
        project_lead.grant(scope, job["conversation_id"])
    row = files.row("turn", job["root"])
    asked, kept = row["data"], row["private"]["request"]
    words = job["words"]
    value = dict(
        job,
        action=asked["action"],
        model=kept["model"],
        file_version_ids=[],
        session_id=None,
        text=SENT.get(job.get("kind", ""), SETTLED)[job["locale"]].format(words=words)
        if words
        else AGAIN[job["locale"]].format(words=stopped_request(files, job["after"])),
    )
    if asked["action"] == "work":
        # What the page opens at each message of the person: every file of the
        # project as it stands. The folders of the first request held none of
        # what the work has made since in a project that began empty: each turn
        # found an empty workspace and wrote the file again, or not at all.
        allowed = {
            folder["id"]
            for folder in files.listing("folder")
            if folder["locality"] != "local_only" and folder["model_use"] == "allow"
        }
        opened = [
            file
            for file in files.listing("file")
            if file["folder_id"] in allowed
            and file.get("version_id")
            and file.get("locality") != "local_only"
            and file.get("availability") != "not_retained"
            and file["id"] != scope.project_data["instructions_file_id"]
        ]
        session = Work(scope).create(
            dict(
                conversation_id=job["conversation_id"],
                folder_ids=sorted({file["folder_id"] for file in opened}),
                base_versions=[
                    dict(file_id=file["id"], version_id=file["version_id"])
                    for file in opened
                ],
            )
        )
        value["session_id"] = session["id"]
    return value


def candidates(repository: ScopedProjects) -> list[dict[str, Any]]:
    with repository.pool.connection() as db:
        return db.execute(
            "SELECT * FROM atlas_projects.supervised_members()"
        ).fetchall()


def ready(
    repository: ScopedProjects, identity: Identity, job: dict[str, Any]
) -> dict[str, Any] | None:
    """The job with what it needs from its project. Each scope is its own
    transaction: they share the organization's lock and never nest."""
    try:
        with repository.scope(identity, identity.org, job["project_id"]) as scope:
            if job["job"] == "judge":
                value: dict[str, Any] | None = dict(job, **material(scope, job))
            elif job["job"] == "review":
                read = project_lead.material(scope, job)
                value = read and dict(job, **read)
            else:
                value = prepared(scope, job)
    except ProjectError as exc:
        if job["job"] == "turn":
            with repository.scope(identity, identity.org) as scope:
                Supervision(scope).failed(
                    Launched(
                        conversation_id=job["conversation_id"],
                        turn_id=job["turn_id"],
                        reason=str(exc.body["error"]),
                    )
                )
        return None
    return value and dict(value, subject=identity.subject, org_id=identity.org)


class Tick(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # The first pass of a service that has just started.
    started: bool = False


def tick(
    repository: ScopedProjects, expires: int, started: bool = False
) -> list[dict[str, Any]]:
    """One minute's pass over everyone who switched the supervisor on."""
    jobs = []
    people = candidates(repository)
    if people:
        # A turn whose process disappeared ends here, and is seen as such below.
        with repository.pool.connection() as db:
            db.execute("SELECT atlas_projects.recover_expired_work_leases(NULL)")
    for person in people:
        identity = Identity(
            person["subject"],
            str(person["member_id"]),
            str(person["org_id"]),
            None,
            person["membership_revision"],
            person["policy_revision"],
            expires,
        )
        with repository.scope(identity, identity.org) as scope:
            due = Supervision(scope).sweep(clock(), started)
        jobs += [value for job in due if (value := ready(repository, identity, job))]
    return jobs


def judged(
    repository: ScopedProjects, identity: Identity, data: Judged
) -> dict[str, Any]:
    """Apply one judgement; the turn it leads to, ready to run, or nothing."""
    with repository.scope(identity, identity.org) as scope:
        value = Supervision(scope)
        row = value.current(str(data.conversation_id), str(data.turn_id))
        kept = value.record["followed"].get(str(data.conversation_id))
    texts: tuple[str, ...] = ()
    if row is not None and kept is not None and data.verdict == "question":
        with repository.scope(identity, identity.org, row["project_id"]) as scope:
            files = ProjectFiles(scope)
            texts = (
                question_of(files, kept["root"]),
                str(files.instructions()["text"]),
            )
    with repository.scope(identity, identity.org) as scope:
        launched = Supervision(scope).judged(data, *texts)
    value_ready = ready(repository, identity, launched) if launched else None
    if launched and launched["job"] == "review" and value_ready is None:
        with repository.scope(identity, identity.org) as scope:
            launched = Supervision(scope).nothing_delivered(data)
        value_ready = ready(repository, identity, launched) if launched else None
    return value_ready or {}


def reviewed(
    repository: ScopedProjects, identity: Identity, data: project_lead.Reviewed
) -> dict[str, Any]:
    """Apply one review; the correction or the look it leads to, or nothing."""
    with repository.scope(identity, identity.org) as scope:
        value = Supervision(scope)
        launched = value.reviewed(data)
    if value.held is not None:
        try:
            with repository.scope(identity, identity.org, value.held[0]) as scope:
                project_stages.tick(ProjectFiles(scope), value.held[1])
        except (ProjectError, psycopg.Error) as error:
            # No room, or a person who may not write: the stage stays known here.
            log.warning("project_stage_unticked error=%s", type(error).__name__)
    return (ready(repository, identity, launched) or {}) if launched else {}


def execute(scope: Scope, method: str, tail: list[str], body: bytes) -> tuple[int, Any]:
    """The person's own page: GET, PUT (one switch), POST read."""
    if not enabled():
        raise ProjectError(409, "feature_not_available")
    value = Supervision(scope)
    if method == "PUT" and not tail:
        value.switch(Switch.model_validate_json(body))
    elif method == "POST" and tail == ["read"]:
        value.read()
    elif method != "GET" or tail:
        raise ProjectError(404, "not_found")
    return 200, value.view()
