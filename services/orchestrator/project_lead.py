"""The review of a led project (services/retrieval/project_lead.py): what the
conversation delivered is read from the project and used by the critic, at the
project's level and on the person's own amount; what stands is recorded, and the
store answers with the turn it leads to."""

from __future__ import annotations

import asyncio
import logging
from decimal import Decimal
from typing import Any
from uuid import uuid4

from packages import privacy
from services.orchestrator import critic
from services.orchestrator.examiner import Delivered, Usage, cause_of
from services.orchestrator.examiner_turn import GatewayCaller, ProductInstruments

log = logging.getLogger(__name__)

FILE_BYTES = 16 * 1024 * 1024
READS = 4
# A review that ends without its report says nothing of the work: it is made once
# more before the project stops for it.
LOOKS = 2
# The bytes held for one review. What does not fit is named to it: left out
# without a word, a file reads as one that was never delivered.
HELD_BYTES = 192 * 1024 * 1024
NOT_READ = (
    "\n\nDelivered too, and not opened here because of their size (never a "
    "missing file): {names}"
)


async def files_of(job: dict[str, Any]) -> list[Delivered]:
    from services.orchestrator.code_api import ExecutionBroker

    broker = ExecutionBroker(job["subject"], job["org_id"], job["project_id"])
    gate = asyncio.Semaphore(READS)

    async def one(file: dict[str, Any]) -> Delivered:
        async with gate:
            content = await broker.content(
                file["file_id"], file["version_id"], FILE_BYTES
            )
        return Delivered(file["name"], bytes(content))

    return list(await asyncio.gather(*(one(file) for file in held(job)[0])))


def held(job: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """The files opened for the review, and the names of those that are not."""
    opened, left, size = [], [], 0
    for file in job["files"]:
        if size + file["size_bytes"] > HELD_BYTES:
            left.append(str(file["name"]))
            continue
        size += file["size_bytes"]
        opened.append(file)
    return opened, left


def scratch(job: dict[str, Any]) -> Any:
    from services.orchestrator.code_workspace import Workspace

    workspace = Workspace(
        str(uuid4()),
        org=job["org_id"],
        project=job["project_id"],
        workspace=str(uuid4()),
        generation=1,
    )
    # What uses the files never reaches the network.
    workspace.egress = False
    return workspace


async def look(job: dict[str, Any]) -> tuple[critic.Report | None, str, Decimal]:
    """(report, why there is none, cost). Never raises."""
    usage = Usage()
    token = privacy.elevate(job["privacy"])
    instruments = ProductInstruments(scratch=lambda: scratch(job))
    try:
        if privacy.owned_only():
            # No second model here, and nothing leaves for a shared one.
            return None, "privacy_level", Decimal(0)
        known = [
            critic.Defect(
                point["what"],
                point["seen"],
                point["expected"],
                point["weight"],
                point["about"],
                cause=point.get("cause", ""),
                replay=point.get("replay", ""),
            )
            for point in job["known"]
        ]
        caller = GatewayCaller(job["model"])
        # The examiner's own judge reads and tries; the other reader is the second
        # witness of each proof. The other way round, a program's review cost 2.14 EUR
        # for 7 defects shown, against 0.32 and 0.37 EUR for 9 and 6, and a page's 1.08
        # against 0.27 EUR: each trial reads the whole source again (2027-01-02).
        left = held(job)[1]
        files = await files_of(job)
        instruments.hold(files)
        request = job["request"]
        if left:
            request += NOT_READ.format(names=", ".join(left))
        for _ in range(LOOKS):
            report = await critic.review(
                request,
                files,
                caller,
                instruments,
                usage,
                known or None,
                job.get("asked") or (),
            )
            # What does not open would not open either the next time.
            if report.completed or usage.failed or report.blind:
                break
        failed = report.blind or (
            usage.failed[-1].cause if usage.failed else "unfinished"
        )
        return report, "" if report.completed else failed, usage.cost_eur
    except Exception as error:  # noqa: BLE001 - said to the person, never raised
        log.warning("project_review_failed error=%s", type(error).__name__)
        return None, cause_of(error), usage.cost_eur
    finally:
        privacy.reset(token)
        await instruments.close()


async def review(job: dict[str, Any]) -> dict[str, Any]:
    """Review, charge the person's day, record; the next job, or {}."""
    from services.orchestrator.budget_identity import person_bucket
    from services.orchestrator.daily_budget import BudgetRefusal, DailyLedger
    from services.orchestrator.project_supervisor import SupervisorBroker

    ledger = DailyLedger()
    report: critic.Report | None = None
    cost = Decimal(0)
    try:
        reservation = ledger.reserve_cost(
            await person_bucket(job["subject"], ledger),
            Decimal(str(job["budget_eur"])),
            job["locale"],
            aliases=(job["subject"],),
        )
    except BudgetRefusal as refusal:
        reason = refusal.category
    else:
        cost = Decimal(str(job["budget_eur"]))
        try:
            report, reason, cost = await look(job)
        finally:
            ledger.settle_cost(reservation, cost)
    points = report.standing() if report is not None else []
    log.warning(
        "project_reviewed completed=%s again=%s found=%d stands=%d cost_eur=%s reason=%s",
        bool(report and report.completed),
        bool(job["known"]),
        len(report.defects) if report is not None else 0,
        len(points),
        cost,
        reason or "-",
    )
    return await SupervisorBroker(job["subject"], job["org_id"], "").call(
        "reviewed",
        dict(
            conversation_id=job["conversation_id"],
            turn_id=job["turn_id"],
            completed=bool(report and report.completed),
            reason=reason[:100],
            cost_eur=float(cost),
            stage=job.get("stage", ""),
            following=job.get("following", ""),
            points=[
                dict(
                    what=point.what,
                    seen=point.shown or point.seen,
                    expected=point.expected,
                    cause=point.cause,
                    weight=point.weight,
                    about=point.about,
                    finding=point.finding,
                    replay=point.replay,
                )
                for point in points
            ],
        ),
    )
