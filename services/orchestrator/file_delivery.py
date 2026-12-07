"""Build chat deliverables from the same engines used by project mode."""

import csv
import io

from packages.doc_render.renderer import RENDERED_SUFFIXES
from packages.text_deliverables import TEXT_MIMES, validate_text
from services.orchestrator.file_content import answer_content, presentable
from services.orchestrator.presentation_delivery import build_project_document
from services.orchestrator.project_document_input import markdown


def _code_blocks(text: str) -> list[str]:
    blocks: list[str] = []
    current: list[str] | None = None
    for line in text.splitlines():
        if current is None and line.startswith("```"):
            current = []
        elif current is not None and line.startswith("```"):
            blocks.append("\n".join(current))
            current = None
        elif current is not None:
            current.append(line)
    return blocks


def _text_content(text: str, suffix: str) -> bytes:
    # The file is the last fenced block when the answer has one (a CSV table after
    # an introduction); otherwise the answer itself is the text of the file (a
    # Markdown checklist written directly). validate_text decides if it is valid.
    blocks = _code_blocks(text)
    body = blocks[-1] if blocks else answer_content(text, preserve_code=True)
    return validate_text(body.encode("utf-8"), "." + suffix).encode("utf-8")


def _delimited_table(block: str) -> list[str] | None:
    """A fenced block that reads as delimited data (CSV, semicolons, tabs) with the
    same number of columns on every row, as Markdown table lines; else None."""
    try:
        dialect = csv.Sniffer().sniff(block, delimiters=",;\t")
        rows = [
            row
            for row in csv.reader(io.StringIO(block, newline=""), dialect, strict=True)
            if row
        ]
    except csv.Error:
        return None
    if len(rows) < 2 or len(rows[0]) < 2 or any(len(r) != len(rows[0]) for r in rows):
        return None

    def cells(row: list[str]) -> str:
        return (
            "| " + " | ".join(cell.strip().replace("|", "\\|") for cell in row) + " |"
        )

    return [cells(rows[0]), "|" + "---|" * len(rows[0])] + [cells(r) for r in rows[1:]]


def _office_document(text: str) -> tuple[str, str]:
    lines = text.splitlines()
    opening = next((line for line in lines if line.strip()), "")
    heading = next((line for line in lines if line.lstrip().startswith("#")), "")
    title = heading[heading.find("#") + 1 :].strip() or opening or "Chat deliverable"
    # Fence lines go; a fenced block of delimited data becomes a table (a model
    # asked for a workbook may still write its table as CSV).
    content: list[str] = []
    block: list[str] | None = None
    for line in lines:
        if line.lstrip().startswith("```"):
            if block is None:
                block = []
            else:
                content.extend(_delimited_table("\n".join(block)) or block)
                block = None
        elif block is not None:
            block.append(line)
        else:
            content.append(line)
    if block is not None:
        content.extend(block)
    return title, "\n".join(content)


def deliver_answer_files(
    text: str, formats: tuple[str, ...], timeout: float
) -> dict[str, bytes]:
    """Return requested files from the shared publication format contract."""
    deliverable: dict[str, bytes] = {}
    for suffix in formats:
        if "." + suffix in TEXT_MIMES:
            deliverable[suffix] = _text_content(text, suffix)
        elif "." + suffix in RENDERED_SUFFIXES:
            title, content = _office_document(text)
            document = build_project_document(
                markdown(content, title),
                "." + suffix,
                [],
                max_bytes=16 * 1024 * 1024,
                timeout=timeout,
            )
            deliverable[suffix] = document.content
        else:
            raise ValueError("unsupported_output_format")
    return deliverable


def answer_ready(
    text: str, formats: tuple[str, ...], *, structured: bool = False
) -> bool:
    """Whether the answer can become the requested files.

    Office formats need presentable sections (render input); a text format only needs
    a non-empty answer, whose content validate_text then checks when the file is built
    (a CSV that is only a heading and a fenced table has no sections, and is valid).
    """
    office = tuple(ext for ext in formats if "." + ext not in TEXT_MIMES)
    text_ok = bool(answer_content(text, preserve_code=True).strip())
    if not office:
        return text_ok
    return text_ok and presentable(text, office, structured=structured)
