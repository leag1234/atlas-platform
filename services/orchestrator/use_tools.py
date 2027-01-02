"""Usage instruments: the agent uses its deliverable as the person will.

use_file opens a workspace office file in the office engine: a spreadsheet is
recalculated, optionally after edits made on a copy, and every formula's value
comes back with what the edits changed; a document, deck or PDF is laid out
into pages that are counted, read and optionally drawn as images. use_app
opens a workspace HTML file in a headless browser, runs the agent's steps
(click, set, key, reload, wait) and returns what the page shows and stores
after each one.

Neither tool says what to try: the agent chooses the scenario a person would
follow. Each result carries the sha256 of the exact bytes used, so evidence of
use is keyed by content. The original file is never modified.

ATLAS_USE_TOOLS switches them (default on; off: not declared, not run).
use_file runs in the Work container (code_worker.use_file); use_app in the
app render container (app_render.use), which needs ATLAS_APP_RENDER.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
from typing import Annotated, Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, ValidationError

log = logging.getLogger(__name__)

NAMES = ("use_file", "use_app")
# The worker's own limit (code_worker.USE_SECONDS) plus a container start.
FILE_SECONDS = 90.0
APP_BYTES = 4 * 1024 * 1024


def enabled() -> bool:
    value = os.environ.get("ATLAS_USE_TOOLS", "on").strip().lower()
    return value not in {"0", "off", "false"}


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


Value = str | int | float | bool | None
# What use_app reports after each step (all by default).
ReadItem = Literal["text", "storage", "console"]
READ_ALL: tuple[ReadItem, ...] = get_args(ReadItem)


class CellEdit(Arguments):
    sheet: str | None = Field(default=None, max_length=200)
    cell: str = Field(pattern=r"^[A-Za-z]{1,3}[1-9][0-9]{0,6}$")
    value: Value = Field(default=None)


class UseFile(Arguments):
    path: str = Field(min_length=1, max_length=1000)
    edits: list[CellEdit] = Field(default_factory=list, max_length=50)
    read: list[Annotated[str, Field(max_length=200)]] = Field(
        default_factory=list, max_length=50
    )
    render: bool = False


class AppStep(Arguments):
    action: Literal["click", "set", "key", "reload", "wait", "hold", "drag"]
    target: str = Field(
        default="",
        max_length=300,
        description="CSS selector, or the label, placeholder or visible text of the element. One of several alike, counted from 0: div.cell:visible >> nth=5",
    )
    value: Value = Field(
        default=None,
        description="set: the value, typed key by key (true or false for a checkbox, an option's label for a list, for a file field the name of a file the page gave to download earlier in these steps or of one beside it, or any name with content); click: what to answer if the page then asks a question in a dialog (false cancels; OK when left out); key: the key name; wait and hold: milliseconds; drag: points in percent of the element, 20,80>70,10",
    )
    content: str | None = Field(
        default=None,
        max_length=20_000,
        description="set on a file field: the text of the file to give, when it is not one the page saved (an older save, a damaged file)",
    )
    times: int = Field(
        default=1,
        ge=1,
        le=100,
        description="click and key: how many times in a row, told as one step (to go past a limit)",
    )


class UseApp(Arguments):
    path: str = Field(min_length=1, max_length=1000)
    steps: list[AppStep] = Field(default_factory=list, max_length=30)
    read: list[ReadItem] = Field(default_factory=lambda: list(READ_ALL), max_length=3)


SCHEMAS: dict[str, type[Arguments]] = {"use_file": UseFile, "use_app": UseApp}
DESCRIPTIONS = {
    "use_file": (
        "Use a workspace office file (xlsx, ods, docx, odt, pptx, odp, pdf) as "
        "the person will open it, without changing it. A spreadsheet is "
        "recalculated by the office engine; edits (sheet, cell, value) are "
        "applied to a copy first, and the result lists every formula's "
        "recalculated value, the formula values the edits changed (before -> "
        "after) and formula errors; read returns cells or ranges (Sheet!A1, "
        "Sheet!A1:C4). A document, deck or PDF is laid out into pages: page "
        "count, text of each page, and with render the pages as PNG images "
        "under /workspace/out/use/. Returns the sha256 of the file used."
    ),
    "use_app": (
        "Use a workspace HTML app in a headless browser as the person will: "
        "open the file with the scripts, styles and data of its folder, run "
        "steps in order (click, hold, drag, set a field's value, key press, reload "
        "the page, wait for text or milliseconds), and get the controls that can be "
        "used and the target that names each, the visible text, field values, the "
        "controls whose look a step changed, "
        "localStorage and sessionStorage, page errors, console errors and dialogs "
        "after each step, the sound the page played since the step before (its "
        "peak: 0 is silence, over 1 is distorted; add a wait step to listen "
        "longer) and the files it gave to download, with what a text file says. A microphone and a camera "
        "are simulated, so a recording can be tried. The steps run on the page "
        "served from an address; opened_by_double_click is there when a browser "
        "refuses part of it once the file is opened from its folder, with the "
        "controls it still shows: a person who is given files opens them that "
        "way. A target is a "
        "CSS selector or the label, placeholder or visible text of the "
        "element. Storage survives reload. No network. Returns the sha256 of "
        "the file used."
    ),
}


def declarations() -> list[dict[str, object]]:
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": DESCRIPTIONS[name],
                "parameters": schema.model_json_schema(),
            },
        }
        for name, schema in SCHEMAS.items()
    ]


def arguments(name: str, raw: str) -> dict[str, Any]:
    """Validated arguments, or ValidationError / ValueError."""
    return SCHEMAS[name].model_validate(json.loads(raw)).model_dump()


async def execute(tools: Any, name: str, raw: str, timeout: float) -> dict[str, Any]:
    """Run one usage tool for a Work turn (tools: WorkTools)."""
    if not enabled() or name not in SCHEMAS:
        return {"error": "unknown_code_tool"}
    try:
        args = arguments(name, raw)
    except ValidationError as exc:
        return {
            "error": "invalid_tool_arguments",
            "details": exc.errors(include_input=False, include_url=False),
        }
    except ValueError:
        return {"error": "invalid_tool_arguments", "details": "arguments must be JSON"}
    if name == "use_file":
        result = await tools.workspace.invoke(
            "use_file", args, min(timeout, FILE_SECONDS)
        )
        return dict(result)
    return await use_app(tools, args, timeout)


async def beside(workspace: Any, path: str, timeout: float) -> dict[str, bytes]:
    """The files a page of the workspace can load from its folder; none when they
    cannot be read: the page is then opened alone, and says what it misses."""
    try:
        read = await workspace.invoke("read_beside", {"path": path}, timeout)
        return {
            str(name): base64.b64decode(content, validate=True)
            for name, content in read["files"].items()
        }
    except Exception as error:  # noqa: BLE001 - said by the page itself
        log.warning("app_files_unread error=%s", type(error).__name__)
        return {}


async def use_app(tools: Any, args: dict[str, Any], timeout: float) -> dict[str, Any]:
    from services.orchestrator import app_render

    path = str(args["path"])
    if not path.lower().endswith((".html", ".htm")):
        return {
            "error": "unsupported_file_type",
            "path": path,
            "next_step": "use_app opens an .html file; office files are opened with use_file",
        }
    read = await tools.workspace.invoke(
        "read_file_bytes", {"path": path}, min(timeout, 60)
    )
    if read.get("error"):
        return {"error": str(read["error"]), "path": path}
    content = base64.b64decode(str(read.get("content", "")), validate=True)
    if len(content) > APP_BYTES:
        return {"error": "file_size_limit", "path": path, "limit_bytes": APP_BYTES}
    digest = hashlib.sha256(content).hexdigest()
    result = await app_render.use(
        content,
        [dict(step) for step in args["steps"]],
        list(args["read"]),
        timeout,
        beside=await beside(tools.workspace, path, min(timeout, 60)),
    )
    return {"path": path, "sha256": digest, "size_bytes": len(content), **result}
