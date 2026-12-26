"""Result numbers of an answer confronted with the turn's own values, acted on once.

number_provenance finds the gaps code can prove (a written calculation that does
not hold, a total that is not the sum of the parts listed with it, a number
stated with a delivered workbook's label and none of its values). With
ATLAS_NUMBER_PROVENANCE=revise the answer goes back to the model once with each
gap and the value code computed:

- a Work answer through the agent loop (loop.py), like the hand-off review: the
  model keeps its tools and may correct and publish the file again;
- a chat answer not yet sent (held for its checks, or an API answer) through one
  rewrite call, kept only when it removes gaps and keeps the answer's links.

A chat answer already streamed is never rewritten: text sent cannot be taken
back, and the invisible review rules out a visible note. Every turn logs one line
(number_provenance.record) with mode, revised, gaps and gaps_after.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from decimal import Decimal, InvalidOperation
import hashlib
import io
import logging
import os
from pathlib import PurePosixPath
from typing import Any, TypeVar

from packages import privacy
from services.orchestrator import number_provenance
from services.orchestrator.number_provenance import FileValues, Labeled, Provenance

LOGGER = logging.getLogger(__name__)
LOAD_SECONDS = 12.0
MAX_BYTES = 16 * 1024 * 1024
MAX_CELLS = 200_000
# Labeled values kept per workbook: enough for any sheet a turn builds.
MAX_LABELED = 4_000
REWRITE_SECONDS = 25.0
REWRITE_BUDGET_EUR = Decimal("0.02")
# A chat rewrite is skipped when less time than this remains for the turn.
MIN_SECONDS = 10.0
REWRITE = (
    "You correct the numbers of an assistant's answer that code found "
    "inconsistent. You receive, for each inconsistent number, what code computed, "
    "then the answer. Replace each listed number with the value code computed and "
    "correct every statement that depends on it (a total, a remainder, a "
    "comparison with a budget or a limit, a conclusion), doing the arithmetic on "
    "the values given. Change nothing else: keep the language, the structure, the "
    "markdown, the links and every other word. Never mention the correction. "
    'Return only a JSON object: {"answer": "the complete corrected answer"}.'
)

Complete = Callable[[dict[str, Any], float], Awaitable[dict[str, Any]]]
Outcome = TypeVar("Outcome")


def _decimal(value: object) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    try:
        found = Decimal(str(value))
    except InvalidOperation:
        return None
    return found if found.is_finite() else None


def _cited(value: Decimal, percent: bool) -> str:
    if percent:
        return number_provenance.shown(value * 100) + " %"
    return number_provenance.shown(value)


def workbook_values(raw: bytes, name: str) -> FileValues:
    """Every number of a workbook, and its computed cells with their labels.

    The computed value of a formula cell is the one the file caches (Atlas's
    builds cache every formula, packages/doc_render/formulas.py); a formula
    without a cached value is skipped, never guessed. Its labels are the row's
    first text cell to its left and the nearest text cell above it in its
    column; each comes with every number of that row or column. The numbers
    written in text cells and formulas, and the sizes of each sheet, serve the
    request's given values (Provenance.given_gaps).
    """
    from openpyxl import load_workbook
    from openpyxl.utils import get_column_letter

    formulas = load_workbook(io.BytesIO(raw), data_only=False)
    values = load_workbook(io.BytesIO(raw), data_only=True)
    found = FileValues(name)
    found.counts.add(Decimal(len(formulas.worksheets)))
    try:
        cells = 0
        for written, computed in zip(formulas.worksheets, values.worksheets):
            rows, width = written.max_row or 0, written.max_column or 0
            cells += rows * width
            if cells > MAX_CELLS:
                raise ValueError("workbook_cells")
            found.counts |= {Decimal(size) for size in (rows, rows - 1, width)}
            grid = [list(row) for row in computed.iter_rows()]
            texts = [list(row) for row in written.iter_rows(values_only=True)]
            for line in texts:
                for text in line:
                    if isinstance(text, str):
                        found.written |= number_provenance.numbers(text)
            numbers = [[_decimal(cell.value) for cell in row] for row in grid]
            columns: dict[int, list[Decimal]] = {}
            for numbered in numbers:
                for column, number in enumerate(numbered):
                    if number is not None:
                        found.values.add(number)
                        columns.setdefault(column, []).append(number)
            headers: set[tuple[str, int]] = set()
            for row_index, row in enumerate(grid):
                label = next(
                    (
                        (column, cell.value)
                        for column, cell in enumerate(row)
                        if isinstance(cell.value, str) and cell.value.strip()
                    ),
                    None,
                )
                for column, cell in enumerate(row):
                    formula = (
                        texts[row_index][column]
                        if column < len(texts[row_index])
                        else None
                    )
                    value = numbers[row_index][column]
                    if (
                        value is None
                        or not isinstance(formula, str)
                        or not formula.startswith("=")
                    ):
                        continue
                    place = f"{written.title}!{get_column_letter(column + 1)}{row_index + 1}"
                    percent = "%" in str(cell.number_format or "")
                    if label is not None and label[0] < column:
                        found.labeled.append(
                            Labeled(
                                str(label[1]),
                                place,
                                _cited(value, percent),
                                value,
                                tuple(row_values(numbers[row_index])),
                            )
                        )
                    header = next(
                        (
                            grid[above][column].value
                            for above in range(row_index - 1, -1, -1)
                            if column < len(grid[above])
                            and isinstance(grid[above][column].value, str)
                            and str(grid[above][column].value).strip()
                        ),
                        None,
                    )
                    if header is not None and (str(header), column) not in headers:
                        # The column's last computed value is cited for its label.
                        last = max(
                            (
                                index
                                for index in range(len(grid))
                                if column < len(texts[index])
                                and isinstance(texts[index][column], str)
                                and str(texts[index][column]).startswith("=")
                                and numbers[index][column] is not None
                            ),
                            default=row_index,
                        )
                        cited = numbers[last][column] or value
                        headers.add((str(header), column))
                        found.labeled.append(
                            Labeled(
                                str(header),
                                f"{written.title}!{get_column_letter(column + 1)}{last + 1}",
                                _cited(cited, percent),
                                cited,
                                tuple(columns.get(column, ())),
                            )
                        )
                    if len(found.labeled) >= MAX_LABELED:
                        return found
    finally:
        formulas.close()
        values.close()
    return found


def row_values(row: list[Decimal | None]) -> list[Decimal]:
    return [value for value in row if value is not None]


def values_of(raw: bytes, suffix: str, name: str) -> FileValues | None:
    """The values of a delivered file, read from its bytes; None when unreadable.

    A workbook gives its cells (workbook_values); a deck its slide count and
    texts; a document or a PDF its texts. Counts of pages, slides and sheets
    stated in the answer stay file_claims' check.
    """
    if not 0 < len(raw) <= MAX_BYTES:
        return None
    try:
        if suffix == ".xlsx":
            return workbook_values(raw, name)
        from packages.doc_render import readback

        document = readback.read(raw, suffix)
        found = FileValues(
            name, number_provenance.numbers("\n".join(document.blocks()))
        )
        if suffix == ".pptx":
            from pptx import Presentation

            slides = Decimal(len(Presentation(io.BytesIO(raw)).slides))
            found.values.add(slides)
            found.counts.add(slides)
        return found
    except Exception as error:  # noqa: BLE001 - an unreadable file adds no values
        LOGGER.warning("number_provenance_file_unread error=%s", type(error).__name__)
        return None


async def load(tools: Any, tracker: Provenance, seconds: float = LOAD_SECONDS) -> None:
    """Read the files the turn delivered from the store, once per version."""
    receipts = [
        receipt
        for receipt in getattr(tools, "deliverables", None) or ()
        if isinstance(receipt, dict)
        and str(receipt.get("file_version_id") or "") not in tracker.loaded
    ]
    broker = getattr(getattr(tools, "execution", None), "broker", None)
    if not receipts or broker is None:
        return
    try:
        async with asyncio.timeout(seconds):
            status, listing = await broker.public("GET", "files")
            if status != 200 or not isinstance(listing, dict):
                return
            stored = {
                str(item.get("version_id")): item
                for item in listing.get("items") or ()
                if isinstance(item, dict)
            }
            for receipt in receipts:
                version = str(receipt.get("file_version_id") or "")
                item = stored.get(version)
                name = str(receipt.get("relative_path") or "")
                suffix = PurePosixPath(name).suffix.lower()
                if item is None or not suffix:
                    continue
                raw = await broker.content(str(item["id"]), version, MAX_BYTES)
                digest = item.get("sha256")
                if (
                    isinstance(digest, str)
                    and hashlib.sha256(raw).hexdigest() != digest
                ):
                    continue
                tracker.loaded.add(version)
                found = await asyncio.to_thread(
                    values_of, raw, suffix, PurePosixPath(name).name
                )
                if found is not None:
                    tracker.add_file(found)
    except Exception as error:  # noqa: BLE001 - the check goes on without the file
        LOGGER.warning("number_provenance_files_unread error=%s", type(error).__name__)


def checked(
    tracker: Provenance, answer: str, conversation: list[str]
) -> list[number_provenance.Gap]:
    """The answer's gaps; a detector failure is no gap."""
    try:
        return tracker.gaps(answer, conversation)
    except (ArithmeticError, ValueError, RecursionError, IndexError):
        LOGGER.warning("number_provenance_failed")
        return []


def missing(tracker: Provenance) -> list[number_provenance.Gap]:
    """The request's given values in none of the delivered files; a detector
    failure is no gap."""
    try:
        return tracker.given_gaps(tracker.request or "")[1]
    except (ArithmeticError, ValueError, RecursionError, IndexError):
        LOGGER.warning("number_provenance_failed")
        return []


async def tracked(
    turn: Awaitable[Outcome],
    tools: Any,
    conversation: list[str],
    task: str = "work",
) -> Outcome:
    """Run a Work turn with its own tracker, then log its check.

    The agent loop sends the answer back when revise finds gaps (loop.py); the
    files are read again here, for the answer sent and a file published again.
    """
    tracker = Provenance() if number_provenance.enabled() else None
    token = number_provenance.current.set(tracker)
    try:
        result = await turn
    finally:
        number_provenance.current.reset(token)
    if tracker is not None and getattr(result, "state", "") == "done":
        await load(tools, tracker)
        number_provenance.record(
            tracker, str(getattr(result, "text", "") or ""), conversation, task
        )
    return result


async def _complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
    from packages.ports import atlas_ports
    from services.orchestrator.model import GatewayModel

    return await GatewayModel.post(
        os.environ.get("ATLAS_GATEWAY_URL", atlas_ports().url("gateway")).rstrip("/")
        + "/agent/complete",
        payload,
        seconds,
    )


async def revised_chat(
    tracker: Provenance,
    answer: str,
    conversation: list[str],
    *,
    profile: str,
    seconds: float,
    complete: Complete | None = None,
) -> tuple[str, Decimal]:
    """The chat answer with its gaps corrected by one rewrite, and the call's cost.

    The rewrite is kept only when code accepts it (not empty, of a comparable
    length, the same links: source_faithfulness.acceptable) and it has fewer
    gaps than the answer; otherwise the answer is sent as it was.
    """
    gaps = checked(tracker, answer, conversation)
    if not gaps or tracker.revised or seconds < MIN_SECONDS:
        return answer, Decimal(0)
    tracker.revised, tracker.first_gaps = True, len(gaps)
    limit = min(REWRITE_SECONDS, seconds - 5.0)
    payload: dict[str, Any] = {
        "messages": [
            {"role": "system", "content": REWRITE},
            {
                "role": "user",
                "content": "GAPS:\n"
                + "\n".join("- " + gap.reason for gap in gaps)
                + "\n\nANSWER:\n"
                + answer,
            },
        ],
        "tools": [],
        "profile": profile,
        "max_tokens": min(8_000, 600 + len(answer) // 2),
        "timeout": round(limit, 1),
        "budget_eur": str(REWRITE_BUDGET_EUR),
        "reasoning_effort": "none",
        "sampling_temperature": 0.0,
        "single_attempt": True,
        "local_enabled": False,
        "response_format": {"type": "json_object"},
    }
    if privacy.owned_only():
        payload["privacy"] = "strict"
    try:
        async with asyncio.timeout(limit + 3):
            reply = await (complete or _complete)(payload, limit + 3)
    except Exception as error:  # noqa: BLE001 - the answer is still delivered
        LOGGER.warning(
            "number_provenance_rewrite_failed error=%s", type(error).__name__
        )
        return answer, Decimal(0)
    try:
        cost = Decimal(str(reply.get("cost_eur") or 0))
    except InvalidOperation:
        cost = Decimal(0)
    cost = cost if cost.is_finite() and cost > 0 else Decimal(0)
    from packages.model_json import object_content
    from services.orchestrator.source_faithfulness import acceptable

    try:
        text = object_content(str(reply.get("text") or "")).get("answer")
    except ValueError:
        return answer, cost
    if not isinstance(text, str) or acceptable(answer, text.strip()):
        return answer, cost
    text = text.strip()
    if len(checked(tracker, text, conversation)) >= len(gaps):
        return answer, cost
    return text, cost
