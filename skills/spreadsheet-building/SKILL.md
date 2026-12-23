---
name: spreadsheet-building
runs: work
description: Build a requested workbook with several linked sheets (monthly sheets and a summary, a tracker whose totals sit on another sheet) as a real XLSX file by code.
---
A workbook whose formulas link several sheets is built with a Python script in the
workspace, using openpyxl, then run with run_command: the .xlsx file the script writes is
saved to the project as a deliverable, like a file publish_document builds. Use
publish_document for a workbook of independent tables; use the script as soon as a summary,
a total or a check reads cells of another sheet, or when publish_document refuses the
workbook twice.

In the script, keep the layout explicit: write each sheet's header and rows from a list, keep
the row number of every total in a variable, and build each formula that reads another sheet
from those variables (='January'!B6), never from a row counted by hand. Fill sample values
with plain numbers, no text in cells a formula computes with.

Before answering, reopen the file with openpyxl and check what the person will see: every
sheet asked for exists, every formula that reads another sheet points at the cell that holds
the value it means (a total, not a header or an empty row), and the yearly or overall total
reads every period once. Fix the script and run it again until that check passes. Name the
file in the answer only once it exists in the workspace.
