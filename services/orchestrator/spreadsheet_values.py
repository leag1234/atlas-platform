"""A published workbook opens with the values its formulas compute.

A workbook written by a script (openpyxl writes formulas without their
results) was delivered with every formula cell empty when opened by a
reader that does not recalculate, although the formulas were right
(staging 375, 0 of 5 budget workbooks with values). Before a workbook is
checked and published, the office engine of the Work container recalculates
it, as use_file does (code_worker.recalculate); when a formula cell holds no
value, or, for a file built in the workspace, a value the engine does not
compute, the engine's file is published instead. Files whose values are
already right are published byte for byte. Never fails a publication: a
workbook the engine cannot open is published as it was, and logged.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
from typing import Any

log = logging.getLogger(__name__)

# Cells read when looking for formulas, as the worker (code_worker.USE_SCAN_CELLS).
SCAN_CELLS = 400000
RECALCULATE_SECONDS = 60.0
MIN_SECONDS = 5.0


def formula_state(raw: bytes) -> tuple[int, int]:
    """(formula cells, formula cells without a cached value) of a workbook."""
    import openpyxl

    formulas = openpyxl.load_workbook(io.BytesIO(raw))
    values = openpyxl.load_workbook(io.BytesIO(raw), data_only=True)
    total = missing = scanned = 0
    for sheet in formulas.worksheets:
        cached = values[sheet.title]
        for row in sheet.iter_rows():
            for cell in row:
                scanned += 1
                if scanned > SCAN_CELLS:
                    return total, missing
                value = cell.value
                if isinstance(getattr(value, "text", None), str) or (
                    isinstance(value, str) and value.startswith("=")
                ):
                    total += 1
                    if cached[cell.coordinate].value in (None, ""):
                        missing += 1
    return total, missing


async def computed(
    tools: Any, document: Any, *, from_workspace: bool, seconds: float
) -> Any:
    """The document to publish: the engine's recalculated workbook when the
    cached values are missing or (for a workspace file) not those the engine
    computes, else the document as it is."""
    from services.orchestrator.terminal_client import VerifiedDocument
    from services.retrieval.project_files import reopen_artifact

    raw = bytes(document.content)
    try:
        total, missing = await asyncio.to_thread(formula_state, raw)
    except Exception:  # noqa: BLE001 - a workbook openpyxl cannot read
        return document
    if not total or (not missing and not from_workspace):
        return document
    workspace = getattr(tools, "workspace", None)
    left = min(seconds, RECALCULATE_SECONDS)
    if workspace is None or left < MIN_SECONDS:
        log.warning(
            json.dumps(
                {
                    "event": "spreadsheet_not_recalculated",
                    "reason": "no_time_or_workspace",
                    "missing": missing,
                }
            )
        )
        return document
    try:
        result = await workspace.invoke(
            "recalculate",
            {
                "content": base64.b64encode(raw).decode(),
                "timeout_seconds": max(1.0, left - 5),
            },
            left,
        )
    except Exception as error:  # noqa: BLE001 - published as it was
        result = {"error": type(error).__name__}
    if not isinstance(result, dict) or result.get("error"):
        log.warning(
            json.dumps(
                {
                    "event": "spreadsheet_not_recalculated",
                    "reason": str((result or {}).get("error", "invalid"))[:80],
                    "missing": missing,
                }
            )
        )
        return document
    counts = {
        "formula_cells": result.get("formula_cells"),
        "missing": result.get("missing"),
        "changed": result.get("changed"),
    }
    if not result.get("recalculated"):
        log.info(json.dumps({"event": "spreadsheet_values_kept", **counts}))
        return document
    try:
        content = base64.b64decode(str(result["content"]), validate=True)
        preview = await asyncio.to_thread(reopen_artifact, content, ".xlsx")
    except Exception as error:  # noqa: BLE001 - published as it was
        log.warning(
            json.dumps(
                {
                    "event": "spreadsheet_not_recalculated",
                    "reason": type(error).__name__,
                    "missing": missing,
                }
            )
        )
        return document
    log.info(json.dumps({"event": "spreadsheet_recalculated", **counts}))
    return VerifiedDocument(content, preview, hashlib.sha256(content).hexdigest())
