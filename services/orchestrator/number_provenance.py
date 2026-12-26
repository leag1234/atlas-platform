"""Number provenance: result numbers confronted with what the turn holds.

A number that an answer presents as the result of a computation (a total, a
difference, an average, a conversion, the right-hand side of a written
calculation) should come from evidence the turn actually holds: a tool result, a
retrieved page, an attached document, a delivered file, or the conversation. This
module finds such numbers, recomputes written calculations deterministically, and
reports counts.

Gaps (``Provenance.gaps``) are the contradictions code can prove, nothing
weaker: a written calculation that does not hold, a total that is not the sum of
the amounts the answer lists just before it, and a number stated with a label of
a delivered workbook that is none of that label's values. A number merely absent
from the evidence is counted, never a gap.

The other direction (given_values, Provenance.given_gaps): a value the person
gives as data in the request of a Work turn should be in the files the turn
delivers. A given value found in none of them is a gap too; the structural
guards that keep counts, years, dates and small numbers out are documented at
given_values.

ATLAS_NUMBER_PROVENANCE: "off" (default); "log" counts and logs; "revise" also
sends an answer with gaps back to the model once with the exact gaps
(answer_numbers.py), then logs.
"""

from bisect import bisect_left, bisect_right
from collections.abc import Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, Inexact, InvalidOperation, localcontext
from itertools import islice
import json
import logging
import os
import re
import unicodedata

from packages import attached_blocks
from packages.limits import LimitError
from services.orchestrator.calculator import calculate

LOGGER = logging.getLogger(__name__)
EVIDENCE_LIMIT = 512_000

# A number: grouped thousands (space, narrow space, comma or dot) or plain digits,
# with an optional decimal part.
NUMBER_TEXT = (
    r"\d{1,3}(?:[   ]\d{3})+(?:,\d+)?"
    r"|\d{1,3}(?:,\d{3})+(?:\.\d+)?"
    r"|\d{1,3}(?:\.\d{3}){2,}(?:,\d+)?"
    r"|\d+(?:[.,]\d+)?"
)
NUMBER = re.compile(rf"(?<![\w.,/])(?<!\w-)(?:{NUMBER_TEXT})(?![\w]|[.,]\d)")
OPERATOR = r"[+\-−×x*/÷]"
# A written calculation: terms joined by operators, then "=" (or "≈", "~") and
# results. Every term is atomic and every space run possessive: a term, once
# read, is never split again. The former nested ambiguous quantifiers tried every
# split of every term when no "=" followed, doubling the time per term (a 14-term
# sum held the interpreter for over a minute, staging 2026-11-15).
# A term reads its number as the first written form that fits; a joined term
# reads the one form followed by an operator or "=" (at most one form is: the
# others end before more digits).
TERM = rf"(?>\(?\s*+(?:{NUMBER_TEXT})\s*+\)?)"
JOINED = rf"(?>\(?\s*+(?:{NUMBER_TEXT})(?=\s*+\)?\s*+[+\-−×x*/÷=≈~])\s*+\)?)"
OPENING = rf"(?>\(?\s*+(?:{NUMBER_TEXT})(?=\s*+\)?\s*+{OPERATOR})\s*+\)?)"
# Terms joined by operators; "last" is the final term.
# A run may start inside a run of spaces only at its first possible start: every
# later start reaches the same next character, and retrying each one would cost
# the square of the run length.
RUN = re.compile(
    rf"(?<![\w.,])(?!(?<=\s)(?<![\w.,]\s)\s)"
    rf"{JOINED}(?:\s*+{OPERATOR}\s*+(?P<last>{JOINED}))++"
)
# The results that follow a run: "= 3530", "= 58 / 7 ≈ 8.29".
RESULTS = re.compile(
    rf"(?:\s*+(?:=|≈|~)\s*+[-−+]?\s*+"
    rf"(?:{OPENING}(?:\s*+{OPERATOR}\s*+{TERM})++|{TERM}))++"
)
PIECE = re.compile(r"[+\-−×x*/÷=≈~]")
# Size caps: a longer calculation, line or answer is skipped, never scanned slowly.
MAX_PIECES = 64
MAX_LINE = 10_000
MAX_SCANNED = 200_000
# Words that announce a computed value just before it, in the five UI languages.
CUE = re.compile(
    r"(?i)(?:\b(?:total\w*|in total|in all|sum|average|mean|median|difference|"
    r"net|remaining|left over|that is|i\.e\.|which (?:is|makes|gives|comes to)|"
    r"increase of|decrease of|"
    r"au total|en tout|somme|moyenne|m[ée]diane|diff[ée]rence|[ée]cart|soit|reste|"
    r"ce qui (?:fait|donne|repr[ée]sente)|hausse de|baisse de|"
    r"insgesamt|summe|durchschnitt|differenz|"
    r"en total|suma|promedio|media|diferencia|"
    r"in tutto|somma|differenza)\b|=|≈|→)"
    r"[^.\n\d]{0,25}$"
)
APPROXIMATE = re.compile(
    r"(?i)(?:≈|~|\b(?:about|around|approximately|roughly|nearly|environ|"
    r"près de|presque|ungefähr|etwa|aproximadamente|circa)\b)[^.\n\d]{0,12}$"
)
DATE_ARITHMETIC = re.compile(r"(?i)\b(?:ago|later|years? old|il y a|plus tard|ans)\b")
YEAR = re.compile(r"^(?:1[5-9]\d\d|20\d\d|2100)$")
HIDDEN = re.compile(
    r"<details>[\s\S]*?</details>|```[\s\S]*?(?:```|$)|`[^`\n]*`"
    r"|!?\[[^\]]*\]\([^)]*\)|https?://\S+|/api/\S+",
    re.IGNORECASE,
)
DETAILS_OPENING = re.compile(r"<details>", re.IGNORECASE)
DETAILS_CLOSING = re.compile(r"</details>", re.IGNORECASE)
BRACKET = re.compile(r"[\[\]]")
# "1 cup = 8 fl oz": a quantity with a unit stated equal to another unit.
CONVERSION = re.compile(r"\d[\d.,/]*\s*[^\W\d_][^=\n\d]{0,20}(?:=|≈)[\s*~]*$")
# Multiline: matched at a line start inside the answer, not only at its beginning.
LIST_MARKER = re.compile(r"^\s*(?:[-*]\s*)?\d+[.)]\s", re.MULTILINE)
SKIPPED_KEYS = frozenset({"url", "link", "reference", "credit_url", "error", "id"})


REVISE = "revise"
# Gaps named in one instruction: the first ones in reading order.
MAX_GAPS = 8
# Parts named in a gap's reason; a longer list is cut with an ellipsis.
MAX_PARTS_SHOWN = 12
# A Work answer is sent back only when this much of the turn's time remains.
MIN_REMAINING_SECONDS = 40.0
# A label is looked for this far before the number it states.
LABEL_REACH = 120
# A label shorter than this many letters names too many things to be matched.
LABEL_LETTERS = 3
# Given values (given_values): a whole number below GIVEN_MIN is never data for
# the check; a whole number written bare (no currency or percent sign, no
# decimal part, no grouping) below BARE_MIN is as often a day, an age, a
# duration or a count as an amount, and is left out.
GIVEN_MIN = Decimal(10)
BARE_MIN = Decimal(100)
# A bare four-digit whole number in this range is a year.
YEAR_RANGE = (Decimal(1900), Decimal(2100))
# Characters joining two numbers into one date, time, range, ratio or size
# ("15/03", "12:30", "10-15", "1920x1080"): such numbers are not values.
JOINERS = "/-:x×–"
# Words of the request quoted on each side of a missing value.
CONTEXT_WORDS = 3
# Powers of a thousand a given value may be written at ("1,2" with a scale word
# for 1 200 000 in the file).
SCALES = 4


def mode() -> str:
    """off, log or revise; any other value is off."""
    value = os.environ.get("ATLAS_NUMBER_PROVENANCE", "off")
    return value if value in {"log", REVISE} else "off"


def enabled() -> bool:
    return mode() != "off"


def number(token: str) -> Decimal | None:
    """Canonical value of a number written in English or European style."""
    text = re.sub(r"[   ]", "", token.strip())
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", text):
        text = text.replace(",", "")
    elif re.fullmatch(r"\d{1,3}(?:\.\d{3}){2,}(?:,\d+)?", text):
        text = text.replace(".", "").replace(",", ".")
    else:
        text = text.replace(",", ".")
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def numbers(text: str) -> set[Decimal]:
    found = set()
    for match in NUMBER.finditer(text):
        value = number(match[0])
        if value is not None:
            found.add(value)
    return found


def visible(text: str) -> str:
    """Answer prose without tool details, code, links or image references.

    An opening that can never close is masked before the substitution: a
    "<details>" with no later "</details>", or a "[" whose next "]" is not
    followed by "(...)". Otherwise the expression would rescan the rest of the
    answer from each of them (10 000 unclosed openings took over 2 seconds). The
    masks are other characters of the same classes, restored afterwards, so the
    result is the same as the plain substitution.
    """
    present = set(text)
    masks = list(
        islice((chr(c) for c in range(0xE000, 0xF900) if chr(c) not in present), 2)
    )
    if len(masks) < 2:
        return HIDDEN.sub(" ", text)
    opening_mask, bracket_mask = masks[:2]
    characters: list[str] | None = None
    last_closing = max((m.start() for m in DETAILS_CLOSING.finditer(text)), default=-1)
    for opening in DETAILS_OPENING.finditer(text):
        if last_closing < opening.end():
            characters = characters or list(text)
            characters[opening.start()] = opening_mask
    last_parenthesis = text.rfind(")")
    following = -1
    for bracket in reversed(list(BRACKET.finditer(text))):
        position = bracket.start()
        if bracket[0] == "]":
            following = position
        elif following < 0 or not (
            text.startswith("(", following + 1) and last_parenthesis > following + 1
        ):
            characters = characters or list(text)
            characters[position] = bracket_mask
    if characters is None:
        return HIDDEN.sub(" ", text)
    hidden = HIDDEN.sub(" ", "".join(characters))
    return hidden.replace(opening_mask, "<").replace(bracket_mask, "[")


def places(token: str) -> int:
    match = re.search(r"[.,](\d+)$", token.strip())
    if match is None or re.fullmatch(r"\d{1,3}(?:[.,]\d{3})+", token.strip()):
        return 0
    return len(match[1])


def matches(stated: Decimal, decimals: int, value: Decimal, tolerance: Decimal) -> bool:
    """True when value, rounded as the answer wrote it, equals the stated number."""
    try:
        quantum = Decimal(1).scaleb(-decimals)
        rounded = value.quantize(quantum, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return False
    if rounded == stated:
        return True
    return tolerance > 0 and abs(value - stated) <= abs(stated) * tolerance


def evaluate(expression: str) -> Decimal | None:
    """Recompute a written calculation with the bounded calculator, never eval."""
    parts: list[str] = []
    for piece in re.findall(rf"{NUMBER_TEXT}|{OPERATOR}|[()]", expression):
        if re.fullmatch(NUMBER_TEXT, piece):
            value = number(piece)
            if value is None:
                return None
            parts.append(format(value, "f"))
        else:
            parts.append({"×": "*", "x": "*", "÷": "/", "−": "-"}.get(piece, piece))
    try:
        return Decimal(calculate(" ".join(parts)))
    except (ValueError, LimitError, InvalidOperation, ZeroDivisionError):
        return None


@dataclass(frozen=True)
class Candidate:
    start: int
    token: str
    value: Decimal
    approximate: bool
    expected: Decimal | None = None
    conversion: bool = False


def calculations(text: str) -> Iterator[tuple[int, int]]:
    """Spans of written calculations, in one left-to-right pass.

    Same spans as one regular expression for a run followed by its results, but a
    run with no result is not scanned again from each of its inner terms: every
    inner start reaches the same run end, where the results are already missing.
    The search resumes at the run's last term, which may start another run.
    """
    position = 0
    while (run := RUN.search(text, position)) is not None:
        results = RESULTS.match(text, run.end())
        if results is None:
            position = run.start("last")
            continue
        yield run.start(), results.end()
        position = results.end()


def scanned(answer: str) -> str:
    """Visible answer text within the size caps; an overlong line becomes spaces."""
    text = visible(answer[:MAX_SCANNED])
    if len(text) <= MAX_LINE:
        return text
    return "\n".join(
        line if len(line) <= MAX_LINE else " " * len(line) for line in text.split("\n")
    )


def candidates(answer: str) -> list[Candidate]:
    """Numbers the answer presents as computed, with their recomputed value if any."""
    text = scanned(answer)
    found: dict[int, Candidate] = {}
    spans: list[tuple[int, int]] = []
    for begin, end in calculations(text):
        spans.append((begin, end))
        written = text[begin:end]
        if len(PIECE.findall(written)) >= MAX_PIECES:
            continue
        sides = re.split(r"\s*(?:=|≈|~)\s*", written)
        values = [
            evaluate(side) if re.search(OPERATOR, side[1:]) else None for side in sides
        ]
        offset = begin
        for index, side in enumerate(sides):
            position = text.index(side, offset)
            offset = position + len(side)
            if index == 0:
                continue
            last = list(NUMBER.finditer(side))
            if values[index] is not None or not last:
                continue
            token = last[-1]
            value = number(token[0])
            if value is None:
                continue
            if re.match(r"\s*+\(?\s*+[-−]", side):
                value = -value
            expected = next(
                (v for v in reversed(values[:index]) if v is not None), None
            )
            start = position + token.start()
            found[start] = Candidate(
                start, token[0], value, "≈" in written or "~" in written, expected
            )
    # Sorted starts make each lookup logarithmic: no rescan per number.
    span_starts = [begin for begin, _ in spans]
    line_starts = [0] + [newline.end() for newline in re.finditer("\n", text)]
    for match in NUMBER.finditer(text):
        if match.start() in found:
            continue
        inside = bisect_right(span_starts, match.start()) - 1
        if inside >= 0 and match.start() < spans[inside][1]:
            continue
        line_start = line_starts[bisect_right(line_starts, match.start()) - 1]
        before = text[max(line_start, match.start() - 40) : match.start()]
        if not CUE.search(before):
            continue
        if match.start() - line_start < 6 and LIST_MARKER.match(text, line_start):
            continue
        value = number(match[0])
        if value is None or value in (0, 1):
            continue
        if YEAR.match(match[0]) and not DATE_ARITHMETIC.search(
            text[match.start() : match.end() + 20]
        ):
            continue
        found[match.start()] = Candidate(
            match.start(),
            match[0],
            value,
            bool(APPROXIMATE.search(before)),
            conversion=bool(CONVERSION.search(before)),
        )
    return [found[key] for key in sorted(found)]


@dataclass(frozen=True)
class Gap:
    """A result number the turn's own values contradict, with the exact reason.

    given: a value of the request missing from the delivered files (start is
    then its offset in the request).
    """

    start: int
    token: str
    reason: str
    given: bool = False


@dataclass(frozen=True)
class Given:
    """A value the person gives in the request, with the words around it."""

    start: int
    token: str
    value: Decimal
    context: str


def _space(character: str) -> bool:
    return character.isspace()


def _marked(text: str, start: int, end: int) -> bool:
    """A currency or percent sign next to the number, one space run allowed."""
    after = end
    while after < len(text) and _space(text[after]) and after - end < 2:
        after += 1
    if after < len(text) and (
        text[after] in "%‰" or unicodedata.category(text[after]) == "Sc"
    ):
        return True
    before = start - 1
    while before >= 0 and _space(text[before]) and start - before < 3:
        before -= 1
    return before >= 0 and unicodedata.category(text[before]) == "Sc"


def _joined(text: str, start: int, end: int) -> bool:
    """Part of a date, time, range, ratio or size: joined to another number."""
    before = text[start - 1] if start > 0 else ""
    after = text[end] if end < len(text) else ""
    return bool(
        (before and before in JOINERS and start >= 2 and text[start - 2].isdigit())
        or (after and after in JOINERS and text[end + 1 : end + 2].isdigit())
    )


def _context(text: str, start: int, end: int) -> str:
    """The request's own words around a value, CONTEXT_WORDS on each side."""
    begin = start
    for _ in range(CONTEXT_WORDS):
        while begin > 0 and _space(text[begin - 1]):
            begin -= 1
        while begin > 0 and not _space(text[begin - 1]):
            begin -= 1
    finish = end
    for _ in range(CONTEXT_WORDS):
        while finish < len(text) and _space(text[finish]):
            finish += 1
        while finish < len(text) and not _space(text[finish]):
            finish += 1
    return " ".join(text[begin:finish].split())


def _decimals(token: str, value: Decimal) -> int:
    exponent = value.normalize().as_tuple().exponent
    written = -exponent if isinstance(exponent, int) and exponent < 0 else 0
    return max(places(token), written)


def given_values(request: str) -> list[Given]:
    """The numbers the person presents as data in a request, first one per value.

    Read with the answer's number reader (NUMBER, number) from the request's
    visible text: attached documents, code, links and inline code are left out.
    Structural guards, never a word list:

    - a number joined to another one by "/", "-", ":", "x" (a date, a time, a
      range, a size) is no value;
    - a whole number below GIVEN_MIN is never kept;
    - a bare whole number (no currency or percent sign, no decimal part, no
      grouping) below BARE_MIN is left out: as often a day, an age, a duration
      or a count as an amount;
    - a bare four-digit whole number between 1900 and 2100 is a year;
    - the sign is dropped: an expense given as 700 may be -700 in the file.

    Counts the file's structure already satisfies (sheets, rows, columns,
    slides) are left out at the check (Provenance.given_gaps).
    """
    text = scanned(attached_blocks.TAGS.sub(" ", request))
    found: dict[Decimal, Given] = {}
    for match in NUMBER.finditer(text):
        token = match[0]
        value = number(token)
        if value is None:
            continue
        value = abs(value)
        start, end = match.span()
        if _joined(text, start, end):
            continue
        whole = value == value.to_integral_value()
        if whole and value < GIVEN_MIN:
            continue
        bare = whole and token.isdigit() and not _marked(text, start, end)
        if bare and value < BARE_MIN:
            continue
        if bare and len(token) == 4 and YEAR_RANGE[0] <= value <= YEAR_RANGE[1]:
            continue
        if value not in found:
            found[value] = Given(start, token, value, _context(text, start, end))
    return list(found.values())


@dataclass(frozen=True)
class Labeled:
    """A computed value of a delivered workbook and the label naming it.

    group: every number of the row (or column) the label names: a number the
    answer states with the label matches the file when it is one of them.
    """

    label: str
    place: str
    cited: str
    value: Decimal
    group: tuple[Decimal, ...]


@dataclass
class FileValues:
    """The values of one file delivered in the turn, as read from its stored bytes."""

    name: str
    values: set[Decimal] = field(default_factory=set)
    labeled: list[Labeled] = field(default_factory=list)
    # Numbers written in text cells and formulas ("=850*12"): present in the
    # file for the given values, never evidence of a result.
    written: set[Decimal] = field(default_factory=set)
    # Sizes of the file's structure: sheets, rows, columns, slides.
    counts: set[Decimal] = field(default_factory=set)


def shown(value: Decimal, token: str = "") -> str:
    """A computed value written like the answer's number it corrects: its
    decimal places and decimal separator; two places when a whole number in the
    answer stands for a fraction."""
    decimals = places(token) if token else 0
    if decimals:
        rounded = value.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)
    elif value == value.to_integral_value():
        rounded = value.to_integral_value()
    else:
        rounded = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP).normalize()
    text = format(rounded, "f")
    if decimals and token.strip()[-decimals - 1] == ",":
        text = text.replace(".", ",")
    return text


def folded(text: str) -> str:
    """Lower case without accents, one character for one: offsets stay valid."""
    return "".join(
        unicodedata.normalize("NFKD", character)[:1].lower()[:1] or character
        for character in text
    )


def _bounded(text: str, begin: int, end: int, label: str) -> bool:
    before = text[begin - 1] if begin > 0 else " "
    after = text[end] if end < len(text) else " "
    return not (before.isalnum() or after.isalnum()) and bool(label)


def _lines(text: str) -> list[tuple[int, int]]:
    spans, start = [], 0
    for line in text.split("\n"):
        spans.append((start, start + len(line)))
        start += len(line) + 1
    return spans


def _item(line: str) -> tuple[int, str] | None:
    """(indentation, text after the marker) of a list item line, else None."""
    body = line.lstrip()
    indent = len(line) - len(body)
    if body[:2] in {"- ", "* ", "+ "}:
        return indent, body[2:]
    digits = len(body) - len(body.lstrip("0123456789"))
    if 0 < digits <= 3 and body[digits : digits + 2] in {". ", ") "}:
        return indent, body[digits + 2 :]
    return None


def _cells(line: str, offset: int) -> list[tuple[int, str]]:
    """(start, text) of each cell of a table row line."""
    cells, start = [], offset
    body = line.strip()
    lead = len(line) - len(line.lstrip())
    position = offset + lead + (1 if body.startswith("|") else 0)
    for cell in body.strip("|").split("|"):
        cells.append((position, cell))
        position += len(cell) + 1
    return cells or [(start, line)]


def _separator(line: str) -> bool:
    cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
    return all(cell and set(cell) <= set(":-") for cell in cells)


def _one_number(text: str) -> str | None:
    found = list(NUMBER.finditer(text))
    return found[0][0] if len(found) == 1 else None


def listed_parts(text: str, start: int) -> list[str] | None:
    """The amounts the answer lists just before the number at ``start``.

    The structure says what belongs together, never a word: the rows above in
    the same table column, or the list items just above (one blank line
    allowed) at one indentation. Every part holds exactly one number; a row or
    item with none, or with several, makes the block ambiguous (None), as does
    a nested item. Fewer than two parts is no list.
    """
    lines = _lines(text)
    index = next(
        (i for i, (begin, end) in enumerate(lines) if begin <= start <= end), None
    )
    if index is None:
        return None
    begin, end = lines[index]
    line = text[begin:end]
    parts: list[str] = []
    if line.lstrip().startswith("|"):
        cells = _cells(line, begin)
        column = max(
            i for i, (cell_start, _) in enumerate(cells) if cell_start <= start
        )
        for above in range(index - 1, -1, -1):
            row = text[lines[above][0] : lines[above][1]]
            if not row.lstrip().startswith("|") or _separator(row):
                break
            row_cells = _cells(row, lines[above][0])
            token = (
                _one_number(row_cells[column][1]) if column < len(row_cells) else None
            )
            if token is None:
                return None
            parts.append(token)
        return parts[::-1] if len(parts) >= 2 else None
    own = _item(line)
    above = index - 1
    if above >= 0 and not text[lines[above][0] : lines[above][1]].strip():
        above -= 1
    indent: int | None = own[0] if own is not None else None
    while above >= 0:
        row = text[lines[above][0] : lines[above][1]]
        item = _item(row)
        if item is None:
            break
        if indent is None:
            indent = item[0]
        if item[0] != indent:
            return None
        token = _one_number(item[1])
        if token is None:
            return None
        parts.append(token)
        above -= 1
    return parts[::-1] if len(parts) >= 2 else None


@dataclass
class Report:
    computed: int = 0
    evidence: int = 0
    conversation: int = 0
    conversion: int = 0
    recomputed: int = 0
    wrong: int = 0
    unsupported: int = 0

    def fields(self) -> dict[str, int]:
        return {
            "computed": self.computed,
            "evidence": self.evidence,
            "conversation": self.conversation,
            "conversion": self.conversion,
            "recomputed": self.recomputed,
            "wrong": self.wrong,
            "unsupported": self.unsupported,
        }


class Pool:
    """Numbers sorted once, as written and as percentages (value × 100).

    A stated number can only match a value within half a unit of its last written
    place, or within its tolerance: a sorted window replaces a pass over the whole
    pool for every candidate (512 000 characters of evidence hold tens of
    thousands of numbers).
    """

    def __init__(self, values: set[Decimal]) -> None:
        self.pending = values
        self.values: list[Decimal] = []
        self.percents: list[Decimal] = []

    def near(
        self, stated: Decimal, decimals: int, tolerance: Decimal
    ) -> Iterator[Decimal]:
        if self.pending:
            finite = [value for value in self.pending if value.is_finite()]
            self.values = sorted(finite)
            self.percents = sorted(value * 100 for value in finite)
            self.pending = set()
        try:
            with localcontext() as context:
                context.prec = 60
                context.traps[Inexact] = True
                reach = max(Decimal(5).scaleb(-decimals - 1), abs(stated) * tolerance)
                low, high = stated - reach, stated + reach
        except (Inexact, InvalidOperation):
            yield from self.values
            yield from self.percents
            return
        for ordered in (self.values, self.percents):
            yield from ordered[bisect_left(ordered, low) : bisect_right(ordered, high)]


@dataclass
class Provenance:
    """Numbers held by this turn's evidence; bounded, never sent anywhere."""

    values: set[Decimal] = field(default_factory=set)
    characters: int = 0
    tool_results: int = 0
    # Files delivered in the turn (answer_numbers.load), by stored version read.
    files: list[FileValues] = field(default_factory=list)
    loaded: set[str] = field(default_factory=set)
    # Whether the answer was sent back for its gaps, and how many it had then.
    revised: bool = False
    first_gaps: int | None = None
    # The person's request of the turn (loop.py) and the given values missing
    # from the files when the answer was first checked.
    request: str | None = None
    first_missing: int | None = None

    def add_file(self, found: FileValues) -> None:
        """A delivered file's values: evidence, and labels the answer may quote.

        A later version of a file replaces the earlier one.
        """
        self.files = [item for item in self.files if item.name != found.name]
        self.files.append(found)
        self.values |= found.values

    def add_text(self, text: str) -> None:
        text = text[: max(0, EVIDENCE_LIMIT - self.characters)]
        self.characters += len(text)
        self.values |= numbers(text)

    def collect(self, value: object) -> None:
        """Collect numbers from a tool result; tool arguments and errors are not evidence."""
        if isinstance(value, dict):
            if value.get("error"):
                return
            for key, item in value.items():
                if key in SKIPPED_KEYS:
                    continue
                if key == "value" and isinstance(item, str):
                    parsed = number(item.lstrip("-"))
                    if parsed is not None:
                        self.values.add(-parsed if item.startswith("-") else parsed)
                    continue
                self.collect(item)
        elif isinstance(value, list):
            for item in value:
                self.collect(item)
        elif isinstance(value, str):
            self.add_text(value)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            self.values.add(Decimal(str(value)))

    def observed(self, output: dict[str, object]) -> None:
        self.tool_results += 1
        self.collect(output)

    def supported(self, candidate: Candidate, pool: "Pool") -> bool:
        decimals = places(candidate.token)
        tolerance = Decimal("0.01") if candidate.approximate else Decimal(0)
        stated = candidate.value
        return any(
            matches(stated, decimals, value, tolerance)
            for value in pool.near(stated, decimals, tolerance)
        )

    def report(self, answer: str, conversation: list[str]) -> Report:
        said = Pool(
            set().union(*(numbers(text) for text in conversation))
            if conversation
            else set()
        )
        held = Pool(self.values)
        result = Report()
        for candidate in candidates(answer):
            result.computed += 1
            if candidate.expected is not None:
                if matches(
                    candidate.value,
                    places(candidate.token),
                    candidate.expected,
                    Decimal("0.01") if candidate.approximate else Decimal(0),
                ):
                    result.recomputed += 1
                else:
                    result.wrong += 1
            elif self.supported(candidate, held):
                result.evidence += 1
            elif self.supported(candidate, said):
                result.conversation += 1
            elif candidate.conversion:
                result.conversion += 1
            else:
                result.unsupported += 1
        return result

    def gaps(self, answer: str, conversation: list[str]) -> list[Gap]:
        """The contradictions code proves, in reading order (module docstring)."""
        text = scanned(answer)
        said = Pool(
            set().union(*(numbers(item) for item in conversation))
            if conversation
            else set()
        )
        held = Pool(self.values)
        found: dict[int, Gap] = {}
        for candidate in candidates(answer):
            tolerance = Decimal("0.01") if candidate.approximate else Decimal(0)
            decimals = places(candidate.token)
            if candidate.expected is not None:
                if not matches(
                    candidate.value, decimals, candidate.expected, tolerance
                ):
                    found[candidate.start] = Gap(
                        candidate.start,
                        candidate.token,
                        f"{candidate.token}: the calculation written just before it "
                        f"gives {shown(candidate.expected, candidate.token)}",
                    )
                continue
            gap = self._sum_gap(text, candidate, tolerance, held, said)
            if gap is not None:
                found[gap.start] = gap
        for gap in self._label_gaps(text, held, said):
            found.setdefault(gap.start, gap)
        return [found[key] for key in sorted(found)][:MAX_GAPS]

    def given_gaps(self, request: str) -> tuple[int, list[Gap]]:
        """The request's given values, counted, and those in no delivered file.

        Presence is the criterion: a value given once, even with a period word,
        cannot be placed structurally. A file value matches when, rounded as the
        request wrote the value, it equals it, whatever its sign; or as a
        percentage (0.2 for 20 %); or at a power of a thousand (1 200 000 for a
        "1,2" written with a scale word). A value equal to a size of the file's
        structure is a count it already satisfies. No delivered file read, no
        gap.
        """
        given = given_values(request)
        if not self.files:
            return len(given), []
        counts: set[Decimal] = set()
        present: set[Decimal] = set()
        for item in self.files:
            counts |= item.counts
            present |= {abs(value) for value in item.values | item.written}
        pool = Pool(present)
        gaps = []
        for value in given:
            if value.value in counts or self._present(value, pool):
                continue
            gaps.append(
                Gap(
                    value.start,
                    value.token,
                    f"{value.token} (… {value.context} …): not found in the "
                    f"delivered file{'s' if len(self.files) > 1 else ''}",
                    given=True,
                )
            )
        return len(given), gaps

    @staticmethod
    def _present(given: Given, pool: "Pool") -> bool:
        decimals = _decimals(given.token, given.value)
        for power in range(SCALES):
            stated = given.value.scaleb(3 * power)
            places_at = decimals - 3 * power
            if any(
                matches(stated, places_at, value, Decimal(0))
                for value in pool.near(stated, places_at, Decimal(0))
            ):
                return True
        return False

    def _sum_gap(
        self,
        text: str,
        candidate: Candidate,
        tolerance: Decimal,
        held: Pool,
        said: Pool,
    ) -> Gap | None:
        """A total that is not the sum of the parts listed just before it.

        Only a total of positive parts no smaller than the largest one: a
        remainder, an average or a difference stated after a list is not its
        sum. A part equal to the sum of the parts before it is a subtotal: the
        list's structure is then not one level, and nothing is claimed.
        """
        parts = listed_parts(text, candidate.start)
        if parts is None:
            return None
        values = [number(part) for part in parts]
        if any(value is None or value <= 0 for value in values):
            return None
        amounts = [value for value in values if value is not None]
        running = Decimal(0)
        for amount in amounts:
            if running and amount == running:
                return None
            running += amount
        if candidate.value < max(amounts):
            return None
        if matches(candidate.value, places(candidate.token), running, tolerance):
            return None
        if self.supported(candidate, held) or self.supported(candidate, said):
            return None
        listed = " + ".join(parts[:MAX_PARTS_SHOWN]) + (
            " + …" if len(parts) > MAX_PARTS_SHOWN else ""
        )
        return Gap(
            candidate.start,
            candidate.token,
            f"{candidate.token}: the {len(parts)} amounts listed just before it "
            f"({listed}) sum to {shown(running, candidate.token)}",
        )

    def _label_gaps(self, text: str, held: Pool, said: Pool) -> Iterator[Gap]:
        """Numbers stated with a label of a delivered workbook and none of its values.

        The labels are the file's own texts, never a word list. A number is
        checked against the label written closest before it in its sentence;
        a label naming several rows with different values is ambiguous and
        skipped, and a number of another order of magnitude than the label's
        value (a count, a duration) is another quantity.
        """
        entries: dict[str, list[tuple[FileValues, Labeled]]] = {}
        for item in self.files:
            for entry in item.labeled:
                key = folded(entry.label).strip(" :*")
                if sum(character.isalpha() for character in key) >= LABEL_LETTERS:
                    entries.setdefault(key, []).append((item, entry))
        if not entries:
            return
        lowered = folded(text)
        for match in NUMBER.finditer(text):
            token = match[0]
            value = number(token)
            if value is None or value == 0 or YEAR.match(token):
                continue
            begin = max(
                text.rfind("\n", 0, match.start()) + 1, match.start() - LABEL_REACH
            )
            for end_mark in (". ", "; ", "! ", "? "):
                cut = text.rfind(end_mark, begin, match.start())
                if cut >= 0:
                    begin = cut + len(end_mark)
            window = lowered[begin : match.start()]
            best: tuple[int, int, str] | None = None
            for key in entries:
                at = window.rfind(key)
                while at >= 0 and not _bounded(window, at, at + len(key), key):
                    at = window.rfind(key, 0, at + len(key) - 1)
                if at >= 0:
                    rank = (at + len(key), len(key), key)
                    best = rank if best is None or rank > best else best
            if best is None:
                continue
            named = entries[best[2]]
            if len({entry.group for _, entry in named}) != 1:
                continue
            source, entry = named[0]
            approximate = bool(APPROXIMATE.search(text[begin : match.start()]))
            tolerance = Decimal("0.01") if approximate else Decimal(0)
            decimals = places(token)
            if any(
                matches(value, decimals, part, tolerance)
                or matches(value, decimals, part * 100, tolerance)
                for part in entry.group
            ):
                continue
            if not (
                _same_order(value, entry.value) or _same_order(value, entry.value * 100)
            ):
                continue
            candidate = Candidate(match.start(), token, value, approximate)
            if self.supported(candidate, held) or self.supported(candidate, said):
                continue
            yield Gap(
                match.start(),
                token,
                f'{token}: not a value of "{entry.label.strip()}" in the delivered '
                f"file {source.name}; the file computes {entry.cited} ({entry.place})",
            )


def _same_order(value: Decimal, reference: Decimal) -> bool:
    """Within a factor of ten, same sign: plausibly the same quantity."""
    if reference == 0 or (value > 0) != (reference > 0):
        return False
    ratio = abs(value / reference)
    return Decimal("0.1") <= ratio <= Decimal(10)


def instruction(gaps: list[Gap], *, work: bool = False) -> str:
    """What the model must correct, each gap with the value code computed.

    Given values missing from the delivered files come in their own part: the
    file gets them, and the answer follows the corrected file.
    """
    stated = [gap for gap in gaps if not gap.given]
    given = [gap for gap in gaps if gap.given]
    parts = []
    if stated:
        redo = (
            " If the delivered file is what is wrong, correct it and publish it again."
            if work
            else ""
        )
        parts.append(
            "Some numbers in your answer contradict what this turn computed or "
            "delivered:\n"
            + "\n".join("- " + gap.reason for gap in stated)
            + "\nCorrect each of these numbers and every statement that depends "
            "on them (a total, a remainder, a comparison with a budget or a "
            "limit, a conclusion), doing the arithmetic on the values above." + redo
        )
    if given:
        parts.append(
            "Some values the person gave in the request are in none of the files "
            "this turn delivered:\n"
            + "\n".join("- " + gap.reason for gap in given)
            + "\nAdd each one to the file where it belongs, with every value "
            "that depends on it (a total, a balance, each period it applies "
            "to), and publish the file again. Leave the file as it is only for "
            "a value that does not belong in it (a value to remove or replace, a "
            "date, a count). Make every number of your answer match the "
            "delivered file."
        )
    return (
        "\n\n".join(parts)
        + " Then give the complete corrected answer, in the same language and "
        "form, without mentioning this check."
    )


current: ContextVar[Provenance | None] = ContextVar("number_provenance", default=None)


def observe(output: dict[str, object]) -> dict[str, object]:
    """Record a tool result for the active turn and return it unchanged."""
    if (tracker := current.get()) is not None:
        tracker.observed(output)
    return output


def log(
    report: Report,
    task_type: str,
    tool_results: int,
    **check: object,
) -> None:
    """Counts only: answer text and numbers never reach the log."""
    # Warning level: staging and production keep warnings only, and this
    # measurement line must reach the journal.
    LOGGER.warning(
        "number_provenance %s",
        json.dumps(
            {
                **report.fields(),
                "task_type": task_type,
                "tool_results": tool_results,
                **check,
            },
            sort_keys=True,
        ),
    )


def record(
    tracker: Provenance, answer: str, conversation: list[str], task: str
) -> None:
    """Log one turn's counts; a detector failure never affects the answer.

    gaps: the gaps of the answer as first checked (before a revision);
    gaps_after: those of the answer sent. given: the values the request gives;
    missing: those in no delivered file when first checked; missing_after:
    those still missing from the files sent.
    """
    try:
        report = tracker.report(answer, conversation)
        remaining = len(tracker.gaps(answer, conversation))
        given, left = tracker.given_gaps(tracker.request or "")
    except (ArithmeticError, ValueError, RecursionError, IndexError):
        LOGGER.warning("number_provenance_failed")
        return
    log(
        report,
        task,
        tracker.tool_results,
        mode=mode(),
        revised=tracker.revised,
        gaps=remaining if tracker.first_gaps is None else tracker.first_gaps,
        gaps_after=remaining,
        files=len(tracker.files),
        given=given,
        missing=len(left) if tracker.first_missing is None else tracker.first_missing,
        missing_after=len(left),
    )
