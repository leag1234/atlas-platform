---
name: graphic-exploration
description: Explore graphic directions for an app icon, logo, pictogram set or palette - propose distinct SVG directions, render comparison boards at real sizes, self-check the board, iterate on the chosen direction, and deliver an export pack plus a one-page spec.
runs: work
max_seconds: 900
delivers: files
---
Use this procedure when the person asks for an app icon, a logo, a pictogram set, a favicon or a colour palette, in chat or in Work.

Ask nothing that can be assumed. State assumptions instead: the fictional or real name of the app, its field, and the platforms it must serve (Android adaptive icon, iOS rounded square, favicon, 16 px). If the person gave none of these, assume a neutral fictional product name, both mobile platforms and a web favicon, and say so.

Propose 4 to 6 distinct directions. Directions must differ in idea, not only in colour: for example a geometric mark, a letterform, a container shape, a pictogram, an abstract signal. Never imitate an existing brand or logo; if asked to copy or closely follow one, say so and propose original directions instead.

Draw each direction as SVG with simple geometry on a fixed grid (a 512 unit viewBox, an 8 unit base grid). Respect the safe zones: the Android adaptive icon safe circle is the central 66% of the canvas (a circle of radius 33% of the width), and the iOS rounded square uses the continuous corner radius of about 22.37% of the width. Keep every essential mark inside the safe circle. Keep strokes and gaps at least 8 grid units so the mark stays legible at 16 px.

Name each variant with a short code the person can answer with, for example D1, D2, D3, D4, D5, D6, plus one or two words (D3 "harbour arch").

Build one board per round with the deterministic helper `board.py` shipped next to this file. The board is always made with that shipped helper, never a script written for the turn. The model writes only the SVG variants and the small JSON sidecar. In Work, switch to the `code` group and use `run_command` with the exact materialised path returned by the skill load, for example:

`python3 .atlas-skills/<loaded-skill-digest>/board.py VARIANTS_DIR META_JSON OUT_DIR [--safe-zone]`

Then switch to a publishing group (`documents`, `spreadsheets` or `presentations`) and use `publish_document` for the deliverables. Each variant appears at 120, 64, 48, 32, 24 and 16 px, in a round crop and in a rounded square, on a light row and a dark row, with the chosen colours and their hex values and a WCAG contrast ratio for any text colour. Pass the safe-zone overlay option when checking Android fit.

Before rendering, count the directions: there must be 4 to 6 distinct directions. Look at the rendered board before showing it. Fix anything cut off, illegible at 16 px, or off-centre, then re-render. Do not show a board you have not looked at.

When the person picks a direction ("D4 bold, safe zone"), refine only that direction in the next round: adjust weight, spacing, safe-zone fit or palette, and re-render the board with the refined variants.

Final delivery, as files in Work: the SVG master, PNG exports at the sizes above, the Android adaptive icon split into foreground and background layers, the iOS sizes, a favicon, and a one-page spec stating the grid, the construction, the colours with hex values, the minimum legible size, and a short do and don't list.
