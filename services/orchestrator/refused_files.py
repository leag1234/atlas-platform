"""A file the project would refuse is said while the turn can still correct it.

A Work turn writes its files in the workspace and they are stored when it
ends. The store refuses some of them for what they hold (a CSV whose rows do
not have the same number of columns, text that is not UTF-8, a picture above
its size). That was discovered at the save, when nobody could act on it: the
turn ended without the file, its reason only a code in the log, after an
examination that had counted the file as delivered.

One check, the store's own (project_files.stored_preview), is made on what the
turn wrote:

- when a file tool writes a file (with_note): the tool's result says that the
  project would not store it as it is, and why; the file is written all the
  same;
- when the turn is about to end (hand_back), for what no note said (a file a
  command wrote): the answer goes back once with each file and its reason,
  through the hook that already sends an answer back (the examiner's when it
  governs the turn, else the same place of the loop), while the turn can still
  afford a correction;
- the examiner reads such a file as written and not delivered, with the reason
  (examiner.REFUSED), never as a file the person receives;
- what is still refused at the save is named with its reason in the answer, in
  the person's language (lines, the refused_ entries of
  work_progress.PLAN_LABELS); the log keeps the code.

A project file the turn changed is not concerned: its new version is stored
without this check of its content.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
import json
import logging
from pathlib import PurePosixPath
from typing import Any

log = logging.getLogger(__name__)

# The check of a file a tool just wrote, at most: the note never holds a turn.
NOTE_SECONDS = 20.0
# Reading the workspace before the turn ends.
EXPORT_SECONDS = 70.0
# Files named in one message or answer, at most.
FILES_SAID = 20

NOTE = (
    "The file is written in the workspace, but as it is the project would not "
    "store it when the turn ends, and the person would not receive it: "
    "{reason}. Correct it now, unless it has to be exactly like this."
)
HAND_BACK = (
    "The turn is about to end and the project would not store these files of "
    "the workspace as they are: the person would not receive them.\n{files}\n"
    "Correct each one where it is, then answer. Leave a file as it is only "
    "when it has to be exactly like this or is not part of the result: the "
    "person is then told that it was not saved, and why."
)


def labels(lang: str) -> dict[str, str]:
    """The service text of the language (the refused_ entries)."""
    from services.orchestrator.work_progress import PLAN_LABELS

    return PLAN_LABELS.get(lang, PLAN_LABELS["en"])


def reason(code: str, facts: Mapping[str, Any], lang: str = "en") -> str:
    """Why the store refuses a file, in words, from its named reason and what
    it measured, for the writer (en) and for the person; a reason without its
    measures is said by its code."""
    words = labels(lang)
    values = dict(facts)
    uneven = values.get("uneven")
    if isinstance(uneven, list):
        rows = [
            words["refused_row"].format(
                line=line, columns=columns, expected=values["expected"]
            )
            for line, columns in uneven
        ]
        more = int(values.get("count", len(uneven))) - len(uneven)
        if more > 0:
            rows.append(words["refused_more"].format(more=more))
        values["rows"] = "; ".join(rows)
    try:
        return words["refused_" + code].format(**values)
    except KeyError:
        return words["refused_other"].format(code=code)


@dataclass(frozen=True)
class Refused:
    """A new file of the turn the project refuses as it is: where it is in the
    workspace, its project path, and the store's reason with its measures."""

    path: str
    name: str
    code: str
    facts: dict[str, Any] = field(default_factory=dict)
    content: bytes = field(default=b"", repr=False)

    def reason(self, lang: str = "en") -> str:
        return reason(self.code, self.facts, lang)


@dataclass(frozen=True)
class Verdict:
    """What the save does with a new file: skip says why it is left out (the
    report's reason), refused what the turn is told of it, and preview is what
    the store keeps beside a file it accepts."""

    skip: str | None = None
    refused: Refused | None = None
    preview: bytes = b""


def verdict(path: str, name: str, content: bytes) -> Verdict:
    """Whether the project stores these bytes under this name as a new file,
    by the store's own check. What the save leaves out without a word (caches,
    empty files, types nobody asked to keep) stays so."""
    from packages.text_deliverables import TEXT_CHARACTER_LIMIT
    from services.orchestrator import work_save
    from services.retrieval import project_files as store

    suffix = PurePosixPath(name).suffix.lower()
    office = (
        suffix in store.PUBLICATION_MIMES
        and suffix not in work_save.IMAGE_MIMES
        and not work_save.allowed_type(name)
    )
    # The store opens an office file itself: it is not opened twice.
    skip = (
        work_save.cache_reason(name) if office else work_save.skip_reason(name, content)
    )
    if skip == "type" and suffix in work_save.IMAGE_MIMES:
        skip = "invalid_image"
    if skip == "size":
        facts = dict(measured=len(content.decode("utf-8")), limit=TEXT_CHARACTER_LIMIT)
        return Verdict(skip, Refused(path, name, "text_size_limit", facts, content))
    if skip is not None and skip not in {"binary", "invalid_image"}:
        return Verdict(skip)
    try:
        preview = store.stored_preview(name, content)
    except store.ArtifactRefused as refusal:
        found = Refused(path, name, refusal.reason, refusal.facts, content)
        if office and refusal.reason not in ("size_limit", "format_mismatch"):
            # One the store cannot open is left out as an unknown type is.
            skip = "type"
        return Verdict(skip or "refused: " + refusal.reason, found)
    except Exception as error:  # noqa: BLE001 - the publication decides, as before
        log.warning(
            json.dumps(
                {"event": "refused_file_unchecked", "error": type(error).__name__}
            )
        )
        preview = work_save.office_preview(name, content) or content
    return Verdict(skip, None, preview)


def at_save(path: str, name: str, content: bytes, error: Any) -> Refused:
    """A refusal only the publication could make (a quota, a name taken, a
    tighter limit of the organization), with the store's own reason."""
    body = getattr(error, "body", None)
    body = body if isinstance(body, dict) else {}
    code = str(body.get("error") or (error.args[-1] if error.args else error))
    # "Artifact verification failed: <reason>".
    named = str(body.get("message") or "").rpartition(": ")[2]
    if code == "invalid_request" and named.isidentifier():
        code = named
    measured = body.get("measurements")
    facts = (
        {key: measured[0].get(key) for key in ("measured", "limit")}
        if isinstance(measured, list) and measured and isinstance(measured[0], dict)
        else {}
    )
    return Refused(path, name, code[:80], facts, content)


# ---- the writer is told ----------------------------------------------------------


def told(tools: Any) -> set[tuple[str, str]]:
    """What the writer was told in this turn: (workspace path, reason code)."""
    found = getattr(tools, "refusals_told", None)
    if not isinstance(found, set):
        found = set()
        tools.refusals_told = found
    return found


def _tell(tools: Any, refused: Sequence[Refused], channel: str) -> None:
    told(tools).update((item.path, item.code) for item in refused)
    log.warning(
        json.dumps(
            {
                "event": "refused_file_told",
                "channel": channel,
                "codes": [item.code for item in refused][:FILES_SAID],
            }
        )
    )


async def with_note(
    tools: Any, name: str, arguments: Any, result: dict[str, Any]
) -> dict[str, Any]:
    """The result of a file tool, with a note when the project would refuse
    the file it wrote. Never fails the call."""
    from services.orchestrator import work_save

    if result.get("error") or not work_save.enabled():
        return result
    try:
        async with asyncio.timeout(NOTE_SECONDS):
            refused = await _written(tools, name, json.loads(arguments))
    except Exception as error:  # noqa: BLE001 - said before the turn ends instead
        log.warning(
            json.dumps(
                {"event": "refused_file_unchecked", "error": type(error).__name__}
            )
        )
        return result
    if refused is None:
        return result
    _tell(tools, [refused], "tool_result")
    return dict(result, note=NOTE.format(reason=refused.reason()))


async def _written(tools: Any, name: str, args: dict[str, Any]) -> Refused | None:
    """The file a tool wrote, when the project would refuse it."""
    from packages.text_deliverables import TEXT_MIMES
    from services.orchestrator import use_evidence, work_save

    path = use_evidence.relative(str(args.get("path", "")))
    if not path or use_evidence.harness_file(path):
        return None
    if name == "write_file":
        content = str(args.get("content", "")).encode()
    elif PurePosixPath(path).suffix.lower() in TEXT_MIMES:
        # An edit names a passage: the file is read back. Source files have no
        # rule of content a passage could break, and cost no call.
        read = await tools.workspace.invoke(
            "read_file_bytes", {"path": path}, NOTE_SECONDS
        )
        content = base64.b64decode(read["content"], validate=True)
    else:
        return None
    refused = (await asyncio.to_thread(verdict, path, path, content)).refused
    if refused is not None and await work_save.stands_for_project_file(
        tools.execution, tools, path, content
    ):
        # A new version of a project file is stored whatever it holds.
        return None
    return refused


def hand_back(tools: Any, refused: Sequence[Refused], fits: bool = True) -> str | None:
    """What the writer is told, once per file and reason, with an answer that
    would end the turn while the project refuses a file it wrote; None when it
    was told already or when the turn cannot afford the correction."""
    from services.orchestrator.tool_failures import round_affordable

    known = told(tools)
    new = [item for item in refused if (item.path, item.code) not in known]
    if not new:
        return None
    if not fits or not round_affordable(tools):
        log.warning(
            json.dumps(
                {
                    "event": "refused_file_not_told",
                    "reason": "turn_budget",
                    "codes": [item.code for item in new][:FILES_SAID],
                }
            )
        )
        return None
    _tell(tools, new, "before_the_end")
    listed = [f"- {item.path}: {item.reason()}" for item in new[:FILES_SAID]]
    if len(new) > FILES_SAID:
        listed.append(f"- and {len(new) - FILES_SAID} more")
    return HAND_BACK.format(files="\n".join(listed))


async def at_final(
    tools: Any, answer: str, executed: list[str], seconds: float
) -> tuple[str | None, Decimal]:
    """The loop's examination of a turn no examiner governs: only whether the
    project would refuse a file the turn wrote. Never raises."""
    from services.orchestrator import work_save

    if not executed or not work_save.enabled():
        # Without a tool call the turn wrote nothing.
        return None, Decimal(0)
    try:
        execution = tools.execution
        async with asyncio.timeout(max(1.0, min(EXPORT_SECONDS, seconds))):
            found = await work_save.turn_files(
                execution,
                tools.workspace,
                tools,
                execution.session["base_file_versions"],
            )
        return hand_back(tools, found.refused), Decimal(0)
    except Exception as error:  # noqa: BLE001 - the save says it at the end
        log.warning(
            json.dumps(
                {"event": "refused_file_unchecked", "error": type(error).__name__}
            )
        )
        return None, Decimal(0)


# ---- the person is told ----------------------------------------------------------


def lines(report: Mapping[str, Any], tools: Any, lang: str) -> str:
    """The files the save could not store, each with its reason, in the
    person's language; "" when there is none. A file an earlier version of
    which was delivered after the save is not said."""
    receipts = getattr(tools, "deliverables", None)
    delivered = {
        str(receipt.get("relative_path"))
        for receipt in (receipts if isinstance(receipts, list) else [])
        if isinstance(receipt, dict)
    }
    left = [
        item
        for item in report.get("refused") or []
        if isinstance(item, Refused) and item.name not in delivered
    ]
    if not left:
        return ""
    words = labels(lang)
    said = [f"- `{item.name}`: {item.reason(lang)}" for item in left[:FILES_SAID]]
    if len(left) > FILES_SAID:
        said.append("- " + words["refused_more"].format(more=len(left) - FILES_SAID))
    return "\n\n" + words["refused_title"] + "\n" + "\n".join(said)
