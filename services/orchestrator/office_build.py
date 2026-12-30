"""Office files built by the ElixirOffice document engine (owner 2026-12-24).

A workbook whose sheets are linked by formulas, written as Markdown for the
renderer, was refused again and again (cross-sheet references, table layout
rules) until the turn ran out of time or steps. The document engine of
ElixirOffice (docengine, maintained by the same team, already serving staging's
previews) runs an ONLYOFFICE Document Builder script and returns a native
XLSX, DOCX or PPTX file whose formulas the office engine computed and stored:
the totals show as soon as the file is opened. Measured 2026-12-24: four
sheets with a cross-sheet summary built in 0.5 s, cached values present.

The model writes the body of the script; this module opens the blank file of
the format before it and saves it after, so the script never names a path. The
engine runs scripts in its own container (no network, read-only, own job
directory): a script is written by the model, which a web page read in the turn
may try to steer. A script error is caught inside the script and written into
the file under a marker, because the engine reports only its exit code: the
message comes back to the model, with the line of the script it is about, so it
can correct the script.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import zipfile
from pathlib import Path
from uuid import uuid4

import aiohttp

# What the caught error is written under, in the built file.
MARKER = "ATLAS_SCRIPT_ERROR"
# What the place of the error in the script follows, after the message.
PLACE = "ATLAS_SCRIPT_LINE"
# Finds the line of the script an error is about. An error raised while the
# script runs names it in its stack. A syntax error does not: "Unexpected
# identifier" came back alone, and a writer sent four scripts in a row without
# knowing what to correct (staging 2026-12-29). A text is parsed from its
# start, so the line is the first one from which the script read up to there
# fails for the same reason; it is only parsed, never run. Whatever this meets,
# the message alone comes back, as before.
_LOCATE = (
    """function (script, error) {
  try {
    var lines = script.split("\\n");
    var reason = function (count) {
      try { new Function(lines.slice(0, count).join("\\n")); return ""; }
      catch (found) { return String(found); }
    };
    var line = 0;
    if (reason(lines.length) === String(error)) {
      var low = 1, high = lines.length;
      while (low < high) {
        var middle = Math.floor((low + high) / 2);
        if (reason(middle) === String(error)) { high = middle; }
        else { low = middle + 1; }
      }
      line = low;
    } else {
      var place = /eval at [^\\n]*<anonymous>:(\\d+):\\d+/.exec(String(error.stack));
      line = place ? Number(place[1]) : 0;
    }
    if (line < 1 || line > lines.length) { return ""; }
    var text = lines[line - 1].replace(/\\s+/g, " ").trim().slice(0, 200);
    return " %s " + line + ": " + text;
  } catch (unknown) { return ""; }
}"""
    % PLACE
)
# The longest script accepted, in characters.
SCRIPT_LIMIT = 120_000


def enabled() -> bool:
    return bool(os.environ.get("ATLAS_DOCENGINE_URL"))


def _caught(suffix: str) -> str:
    """The statements that write the caught error into a file of this format."""
    if suffix == ".xlsx":
        return (
            f'Api.AddSheet("{MARKER}");'
            f' Api.GetSheet("{MARKER}").GetRange("A1").SetValue("{MARKER} " + failed);'
        )
    if suffix == ".docx":
        return (
            "var note = Api.CreateParagraph();"
            f' note.AddText("{MARKER} " + failed);'
            " Api.GetDocument().Push(note);"
        )
    return (
        "var slide = Api.CreateSlide();"
        ' var shape = Api.CreateShape("rect", 8000000, 1000000,'
        " Api.CreateNoFill(), Api.CreateStroke(0, Api.CreateNoFill()));"
        f' shape.GetDocContent().GetElement(0).AddText("{MARKER} " + failed);'
        " slide.AddObject(shape); Api.GetPresentation().AddSlide(slide);"
    )


def full_script(body: str, suffix: str) -> str:
    """The complete builder script: blank file, the model's body, save."""
    kind = suffix.lstrip(".")
    return (
        f'builder.OpenFile("empty/new.{kind}");\n'
        # Through eval, a syntax error is caught as well: written inline, it
        # stopped the whole script and the engine reported only its exit code
        # (staging 369, five failed builds in a row with nothing to correct).
        f"var atlasScript = {json.dumps(body)};\n"
        "try {\n"
        "eval(atlasScript);\n"
        "} catch (error) {\n"
        f"var failed = String(error) + ({_LOCATE})(atlasScript, error);\n"
        f"{_caught(suffix)}\n"
        "}\n"
        "Api.Save();\n"
        f'builder.SaveFile("{kind}", "result.{kind}");\n'
        "builder.CloseFile();\n"
    )


def script_error(raw: bytes) -> str | None:
    """The error the script caught, read from the built file's parts, or None.

    Read from the package itself: a file built after an error may hold an
    empty sheet or slide that the store's reader refuses."""
    import html

    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            for name in archive.namelist():
                if not name.endswith(".xml"):
                    continue
                text = archive.read(name).decode("utf-8", "replace")
                start = text.find(MARKER)
                if start >= 0:
                    found = text[start + len(MARKER) :].split("<", 1)[0]
                    return html.unescape(found).strip()[:700] or "unknown error"
    except zipfile.BadZipFile:
        return None
    return None


def explained(error: str) -> str:
    """What the writer is told of a script error: the message, then the line it
    is about on a line of its own, so that the same error met on another line
    is still the same error (tool_failures.error_code)."""
    message, located, place = error.partition(" " + PLACE + " ")
    said = (
        f"script_error: {message}. Correct the script and call build_office_file again."
    )
    if not located:
        return said
    line, _, text = place.partition(": ")
    return f"{said}\nThe error is at line {line} of the script: {text}"


def numbers_as_text(raw: bytes) -> str | None:
    """The first cell a formula computes with that holds a number as text, or None.

    A workbook built from a script with SetValue("1200") instead of
    SetValue(1200) summed text: its totals all showed 0 (staging 370, a
    donations workbook). The renderer's formula evaluator finds such a cell
    with its sheet; any other finding of that evaluator (a function it does
    not compute, for one) is left to the engine, which computed the file.
    """
    import tempfile

    from packages.doc_render.formulas import cache_formulas

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "built.xlsx"
        path.write_bytes(raw)
        try:
            cache_formulas(path)
        except ValueError as error:
            reason = str(error)
            if reason.startswith("formula_requires_numeric_cells:"):
                return reason.split(":", 1)[1]
        except Exception:  # noqa: BLE001 - not a workbook this evaluator reads
            return None
    return None


async def build(body: str, suffix: str, timeout: float) -> bytes:
    """The file the engine built from the script body. Raises ValueError with a
    reason the model can act on."""
    if not enabled():
        raise ValueError("office_build_unavailable")
    if not body.strip() or len(body) > SCRIPT_LIMIT:
        raise ValueError(f"script must hold 1 to {SCRIPT_LIMIT} characters")
    job = "atlas-" + uuid4().hex
    # Fields without a file name: the engine reads a named file part as an
    # input file, and a form of text fields alone would be sent URL-encoded.
    form = aiohttp.MultipartWriter("form-data")
    for name, value in (
        ("script", full_script(body, suffix)),
        ("options", json.dumps({"output_dir": f"/work/out/{job}"})),
    ):
        part = form.append(value)
        part.set_content_disposition("form-data", name=name)
    url = os.environ["ATLAS_DOCENGINE_URL"].rstrip("/") + "/v1/build"
    try:
        async with aiohttp.ClientSession(
            trust_env=False, timeout=aiohttp.ClientTimeout(total=min(timeout, 90))
        ) as client:
            async with client.post(url, data=form) as response:
                raw = await response.read()
                status = response.status
    finally:
        # The engine keeps a copy of the outputs in its work directory.
        work = os.environ.get("ATLAS_DOCENGINE_WORK")
        if work:
            shutil.rmtree(Path(work) / "out" / job, ignore_errors=True)
    if status != 200:
        try:
            error = json.loads(raw).get("error", {})
        except ValueError:
            error = {}
        code = str(error.get("code") or status)
        message = str(error.get("message") or "")[:300]
        raise ValueError(f"office_build_failed: {code}: {message}")
    kind = suffix.lstrip(".")
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            name = next(n for n in archive.namelist() if n.endswith("." + kind))
            return archive.read(name)
    except (zipfile.BadZipFile, StopIteration):
        raise ValueError("office_build_failed: no file was built") from None
