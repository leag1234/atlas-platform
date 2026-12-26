# Deterministic document renderer spike

Task H implements REQ-ENG-004 and REQ-ENG-007: the model supplies structured
content; trusted code builds files. This library is not integrated into Atlas.

```python
from pathlib import Path
from packages.doc_render import Content, render

content = Content.model_validate({
    "title": "Project update",
    "sections": [{"heading": "Progress", "bullets": ["Review completed"]}],
})
result = render(content, Path("update.pdf"), image_root=Path("assets"))
assert result.pagination_verified
```

Install `packages/doc_render/requirements-dev.txt` into an isolated environment.
For a shared project environment, use a worktree-local `pip --target` directory
and add it to `PYTHONPATH`; do not modify the shared environment. Run:

```bash
ATLAS_SEARCH_PROVIDER=serpapi python -m unittest tests.test_doc_render -v
python -m tests.doc_render_bench output/deck.pptx --sections 10
python -m tests.doc_render_bench output/document.pdf --sections 40
```

The schema accepts a title, substantive sections, paragraphs, bullets, rectangular
tables and relative PNG/JPEG image paths contained by an explicit asset root.
Blank/control text, unknown fields, unsupported font characters and oversized
content fail explicitly. A table cell may be empty (a value to fill in later):
it stays empty in every format, with no placeholder character, and is a truly
empty cell in XLSX, read by formulas as Excel reads it (0 in arithmetic, skipped
by SUM, MIN, MAX, COUNT and AVERAGE). A table needs at least one column name.
The caller owns output paths and asset permissions.

Emoji (`emoji.py`) are drawn from the system's colour emoji font (Noto Color
Emoji, SIL OFL 1.1, Debian `fonts-noto-color-emoji`): a PDF page draws each one
as a picture at the size of its text (a paragraph of emoji alone at 48 pt), the
Office formats keep the character for their viewer's emoji font, and
`preview.first_page` draws the first page from the same layout for the
deliverable check. Without that font an emoji is left out and
`glyphs.left_out` names it, so that a delivery never claims it.

Table cells are read as typed (`cells.py`). Inline Markdown is never shown:
`**TOTAL**` is a bold cell in XLSX and a bold run in DOCX, and is plain text in
PDF and PPTX; backticks are dropped and a link keeps its text (and its address
in XLSX when the cell is only that link). Emphasis opens and closes at word
boundaries, so `2*3*4` and `*args` are untouched, and underscores are never
emphasis. A title, a heading, a paragraph and a bullet are read with the same
rules: bold and italic runs in DOCX (a heading keeps the weight of its style
and takes italics only), a bold or italic cell in XLSX when the whole text is
emphasised, plain text in PDF and PPTX. There a link keeps its address after
its text, `the plan (https://example.org/plan)`, and a text that starts with
`=` is kept as typed. `Content.texts()` gives every text as displayed and
`Content.typed()` as typed: a source excerpt quoted with its markers is found
in the typed text and displayed without them. In XLSX a cell typed as a number is a number in every table, with a
number format that shows it as typed: `12.50`, `1 250,00 €`, `1,250.00`, `$40`,
`45 %` (which holds 0.45). French and English notations are read. What may be
something else stays text: dates, phone numbers, leading zeros, `1/2`, version
numbers, and `1,250` or `1.250` unless other numbers of the same table settle
the notation. Headers are never numbers. A formula that would add up, count,
compare or compute with text that begins like a number is refused with
`formula_requires_numeric_cells:<cell>:sheet_<sheet>`; IFERROR does not hide it. A
total (one range in SUM, AVERAGE, MIN or MAX, the amounts of SUMIF, or cells
added and subtracted) takes the number format of the cells it adds up.

In XLSX each section is a sheet named after its sub-heading, else its heading
(`spreadsheet.sheet_titles`), as Excel can keep it: the characters `: \ / ? * [ ]`
become spaces, no apostrophe at either end, at most 31 characters (cut between
words), never empty (the section's number then), never `History`, and no two
names equal without case (a later one takes ` (2)`, ` (3)`...). In reason codes
a sheet is named by its title when the title holds only ASCII letters, digits
and `_`, else by its position (`formulas.sheet_code`). The first table of a section
starts at cell A1 of its sheet (header in row 1, first data row in row 2); the
title, the heading, the paragraphs and the bullets follow it after one empty
row, then any other table. A cell reference therefore means the same cell to
the author of the table, in the file and to the person who opens it: nothing
written above a table shifts its formulas. In XLSX a table cell that starts
with `=` is a formula whether or not its table has `formulas` set, with the
same evaluation, cached value and refusals; a cell typed with an apostrophe
before it (`'=A1`) is the text `=A1` in every format, marked in XLSX as Excel
marks such a cell. DOCX, PDF and PPTX show a cell that starts with `=` as it
was typed and calculate nothing. Only that first table holds
formulas (`formula_table_not_first:sheet_<sheet>` otherwise), and every reference
of a formula, in the branches IF does not evaluate too, stays inside such a
table, its own or the one of another sheet (`'Sheet name'!B2`); a reference to a note
or beyond the last row is refused with
`formula_reference_outside_table:<cell>:sheet_<sheet>:refers_to:<reference>:sheet_<sheet>:table_ends_at:<last cell>`,
the cell being the one that holds the formula, then the reference that falls
outside (a range written with `_` for `:`) and the last cell of the table it
points to (`none` when that sheet has no table a formula may use). `total_findings` (`spreadsheet.py`) lists, for a rendered
file, the totals whose range starts on the header row or stops before the last
row above them; tests use it, publication does not refuse them.

A sheet prefix follows Excel's grammar (`formulas.needs_quotes`): a name is
written bare only when it starts with a letter or `_`, holds only ASCII
letters, digits, `_` and `.`, and cannot be read as a cell (`T1`, `Q4`), an
R1C1 reference or a logical value; any other name is quoted, inner
apostrophes doubled (`'2025'!B2`, `'Sales EU'!B2`, `'O''Brien'!B2`). A prefix
is read quoted or not and without case, as Excel compares sheet names. In a
rendered workbook a sheet is known by its title, by its section's heading or
sub-heading as written (when no other sheet carries that name), and by its
section's number, as earlier workbooks wrote it (`2!B2`), in that order.
Every prefix is written into the file as the sheet's title, quoted when
needed, so the file holds references Excel reads. A prefix that names no
sheet is refused with
`unknown_formula_sheet:<name>:cell_<cell>:sheet_<sheet>:sheets_1_to_<count>`,
followed by `named_<titles>` when the titles fit a reason code; on a workbook
built elsewhere the sheets are listed by title when they fit, else counted. A function outside the list is refused with
`unsupported_formula_function:<name>`. MATCH computes exact matching only
(`match_type` 0; text without case and without wildcards) and INDEX one cell
of a range (`INDEX(range, row, column)`, or the nth cell of one row or
column); a value not found is #N/A and a position outside the range #REF!,
both caught by IFERROR, and the other forms are refused with a named reason.

A first heading that says the title again (a Markdown text that opens with its
title) is written once, in every format.

In DOCX and PDF the sections follow each other on the page. A page break is
placed only where it is asked for (`Content.cover`, a title page;
`Section.page_break`, written `\newpage` alone on a line of the Markdown
input) and before a very long section (at least 1.5 pages, when the page it
would start on is already half full). The DOCX writer takes these breaks from
the PDF layout and lets Word flow the rest; headings keep with the text that
follows them, a lead-in sentence ending with a colon keeps with the list or
table it introduces, and a list of up to six points stays on one page (a
longer one never leaves its first or last point alone): the same rule
(`layout.kept_with_next`) sets "keep with next" in the DOCX and moves the
blocks in the PDF layout. `form.py` measures the form of a report on its
rendered PDF (the file itself, or the PDF of the same content for a DOCX): a
nearly empty page that is not the last, at least twice the pages the content
needs, a heading or a lead-in sentence at a page foot. `verify(..., report_root=...)` reports these findings
and the deliverable check refuses a file once with them.
`tools/document_quality.py` scores any DOCX or PDF the same way on the PDF
LibreOffice prints.

`calculated.py` compares a workbook with the request it answers. It finds
`formulas_requested_but_missing` when the request asks for calculated values
(a small word list in English, French, German, Spanish and Italian; "without
formulas" is not a request) and no table holds a formula, and
`calculated_column_empty` or `calculated_row_empty` when a column or a row
named as a derived quantity holds at most its own total: a relation between
columns (Difference, Average, Pace) in a table with formulas elsewhere or for
such a request, an amount (Total, Balance, Percentage), which may be typed,
only for such a request. A list, or a template for a request that asks for no
calculation, is never found. Publication refuses each reason once per turn,
says how a calculated cell of an empty row is written (`=IFERROR(C2/B2,"")`,
`=IF(B2="","",B2-C2)`), then publishes the same content as it is with a note
that the answer must not claim a calculation.

`references.py` reads a built workbook, whoever built it (the renderer or the
office engine), on what its formulas read rather than on what they compute:
the evaluator proves a cached value equals its formula, not that the formula
reads the lines its label names. `formula_view` lists each formula cell with
its computed value, its formula and the labelled cells it reads (the label of
a cell is the first text left of it in its row, else above it in its column),
showing repeated sheets once; `formula_values` and `workbook_text` give what
each formula cell shows, so models read values, never formula text.
`findings` returns, with structural rules only: `aggregate_range_leaves_out_cells`
(typed numbers fill the range's own column, or row, from its end to the
formula's row, wherever the formula is, or sit right above the first number of
its block when nothing reads them), `reference_beside_total` (a formula adding
or subtracting only typed lines that each sit on the row beside a formula
totalling their column), `reference_reads_other_line` (a formula copying one
cell whose own label, its line's or its column's, is exactly the name of
another single line of the sheet it reads), `parallel_reference_misaligned`
(formulas of one column or row of a sheet, of the same shape, each reading
another sheet, or the references of one sum, where most cells read share a
label and one does not; never grouped by the address read, since sheets of
different lengths keep their totals at different rows), `parallel_range_misses_row`
(a range of such a group stops above a typed number on one sheet only),
`formula_reads_only_empty_cells` (every input, followed through formulas, is
empty, in a workbook without any typed number, or while other sheets hold
typed numbers in the shape of the range read: a summary totalling its own
empty column while the months hold the data; a calculation on its own row,
a formula whose column or row neighbours of the same shape read data, and an
empty copy of a filled sheet are lines or sheets to fill in) and
`value_copied_from_formula` (typed numbers, two or more in one row or column,
each equal to a result of another sheet: a formula cell the copying sheet
never reads, the sum of a block of typed numbers no formula totals, or the
sum of one cell over parallel sheets; the refusal names the reference or SUM
to write). A copy needs a value of 10 or more, decimals equal within 0.005,
and never a value typed on another sheet in the same role (a line or column
of the same name, such as a salary typed every month).
`ATLAS_FILE_DEPENDENCIES=off` leaves out the copies and the empty-input rule
of a workbook that holds data.
Publication (`project_document_tools.substance_check`) refuses each kind once
per turn, when the turn has time for the repair, with each formula as the
view shows it; then the file is published and the findings are logged
(`publish_kept_after_refusal`), with no note asking the person to check it.
`ATLAS_FILE_SUBSTANCE=off` restores formula text and no check.

A table has up to 60 columns in XLSX, where it is not laid out on pages, and up
to 14 in DOCX, PDF and PPTX (`table_columns_limit:14` beyond). Above eight
columns the type is smaller (9 pt up to 11 columns, 7 pt up to 14) and a DOCX
page is turned to landscape with narrow side margins; an XLSX sheet then fits
each column to its content instead of the fixed width.

PPTX uses python-pptx, DOCX uses python-docx, XLSX uses openpyxl, and PDF uses
ReportLab with its bundled Vera font. All document text comes from the input.
Formula-shaped values are literal text unless the table sets `formulas`. PDF and
slides share measured layout, wrap and paginate overflow, and reject oversized
atomic rows. ZIP metadata and PDF identifiers are deterministic. Output replaces
the destination only after reopening and verification.

Verification counts real PDF pages and PPTX slides, requires text on every unit,
and checks supplied text. DOCX and XLSX reopen with document/worksheet checks;
**their physical pages are unverified**. `verify(..., require_pagination=True)`
rejects them. A separately generated PDF does not prove Office layout fidelity.
PDF font embedding is checked in tests; Office font substitution, tables across
page breaks and clipped Office content require an actual renderer. Raster/image
presence and readable text are necessary checks, not proof of semantic quality.

## ElixirOffice evaluation

Recommendation: **do not adopt it yet**. Revisit the native converter specifically
for Office-to-PDF rendering and verification, retaining structured Python builders.
[The WASM study](https://github.com/leag1234/elixiroffice/blob/5d95d64a7b3178ecac8a4e0c341064cdc09a602d/docs/wasm.md)
says headless Office-to-PDF/image needs native doctrenderer/sdkjs; WASM PDF writing
consumes an editor-produced drawing stream. Its writer is not a standalone Office
layout engine. The documented native entry point is `x2t task.xml`; the service
uses `POST /converter`. Neither was executed in this spike.

The beta1 image manifest contains 5,220,612,608 bytes of uncompressed layers;
normal containerd blob retention plus extraction could exceed the 8 GB task cap.
No image was pulled. LibreOffice is absent. ElixirOffice offline operation,
conversion latency, memory and fidelity are therefore **unmeasured**.

Five fresh Python processes per case measured median build plus verification:
10 slides 45.67 ms, 10-page PDF 26.98 ms, 40-page PDF 82.96 ms. Fresh process totals
were 486, 463 and 580 ms; peak RSS was below 95 MiB across the five workloads.
These are synthetic section-based documents, not dense reports or an Office
conversion comparison. All 50 generated PDF pages rasterized with text; French
accents, tables, lists and images are covered by offline tests.

[LICENSE](https://github.com/leag1234/elixiroffice/blob/5d95d64a7b3178ecac8a4e0c341064cdc09a602d/LICENSE)
and [NOTICE](https://github.com/leag1234/elixiroffice/blob/5d95d64a7b3178ecac8a4e0c341064cdc09a602d/NOTICE)
identify AGPL-3.0-only and component notices. Network deployment, linking,
redistribution and corresponding-source scope need owner legal review; process
separation is not a legal conclusion. No upstream implementation was copied.
