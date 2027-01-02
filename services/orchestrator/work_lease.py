"""The right of a turn to go on, renewed while it runs.

A turn holds its session for thirty seconds at a time. One renewal that got no
answer ended the whole turn as if the person had stopped it, and a project led by
the supervisor was left there: nobody starts again what a person has stopped
(2027-01-02, a database busy for 17 seconds). No answer is asked for again while the
session is still held, and losing it is a failure of Atlas, to be started again.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

# The lease granted by the project store (project_work.turn).
HELD_SECONDS = 30.0
EVERY_SECONDS = 5.0
AGAIN_SECONDS = 1.0


def passing(error: Exception) -> bool:
    """No answer, as opposed to a refusal."""
    from services.retrieval.project_identity import ProjectError

    return error.status >= 500 if isinstance(error, ProjectError) else True


async def asked(call: Any, operation: str, data: dict[str, Any]) -> Any:
    """A question that changes nothing, put again when it got no answer."""
    started = time.monotonic()
    while True:
        try:
            return await call(operation, data)
        except Exception as error:
            if not passing(error) or time.monotonic() - started >= HELD_SECONDS:
                raise
        await asyncio.sleep(AGAIN_SECONDS)


class Renewal:
    def __init__(self, execution: Any) -> None:
        self.execution = execution
        # The session was lost to a failure: nobody asked for the turn to stop.
        self.lost = False

    async def keep(self, turn: asyncio.Task[Any]) -> None:
        from services.retrieval.project_identity import ProjectError

        held, unanswered = time.monotonic(), False
        while True:
            await asyncio.sleep(AGAIN_SECONDS if unanswered else EVERY_SECONDS)
            try:
                await self.execution.turn("renew")
                held, unanswered = time.monotonic(), False
            except (ProjectError, OSError, ValueError) as error:
                if passing(error) and time.monotonic() - held < HELD_SECONDS:
                    unanswered = True
                    continue
                self.lost = unanswered or passing(error)
                turn.cancel()
                return
