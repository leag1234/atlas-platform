"""Which language is being spoken: decided by listening, never before.

Identification is unsure on the first second of speech and right after about three (dictation
set, 59 recordings, 2026-12-29: 56 right at 1.5 s, one of the errors with 0.94 certainty; all
right from 3 s). So the first answer is a guess that later speech corrects, and the languages
the person is known to use (browser, interface) only settle a guess that is unsure.

A change of language later in a dictation needs more: a clear majority for the new language and
almost nothing left for the current one, over enough speech.
"""

from collections.abc import Collection, Sequence

from services.stt.speech_engine import Heard, base_language

SURE = 0.6  # share of the best language above which a guess needs no other clue
ENOUGH_S = 3.0  # seconds of speech after which identification was always right
PLENTY_S = 5.0  # after this much speech the answer stands, even with a low share
SHORT_S = 1.5  # the least speech that may change a language the person is known to use
WHOLE_S = 2.0  # the least speech of a finished sentence that may change to any language
MARKS_S = (SHORT_S, ENOUGH_S, PLENTY_S)  # speech heard at each identification


def best(heard: Heard, covered: Collection[str]) -> tuple[str, float] | None:
    """The likeliest language the engine can write."""
    for code, share in heard.languages:
        if base_language(code) in covered:
            return code, share
    return None


def first_guess(
    heard: Heard, covered: Collection[str], known: Sequence[str]
) -> str | None:
    """The language to start with: the likeliest, or when that is unsure the likeliest of
    the person's languages if it is nearly as likely."""
    found = best(heard, covered)
    if found is None:
        return next((code for code in known if code in covered), None)
    if found[1] >= SURE:
        return found[0]
    for code, share in heard.languages:  # best first
        if base_language(code) in known and base_language(code) in covered:
            return code if share >= found[1] / 4 else found[0]
    return found[0]


def settled(heard: Heard) -> bool:
    """Enough was heard: from now on only a change of language changes the answer."""
    top = heard.languages[0][1] if heard.languages else 0.0
    return heard.seconds >= PLENTY_S or (heard.seconds >= ENOUGH_S and top >= SURE)


def correction(heard: Heard, current: str, covered: Collection[str]) -> str | None:
    """Another language than the first guess, while the answer is not settled."""
    found = best(heard, covered)
    if found is None or found[0] == current:
        return None
    code, share = found
    if heard.seconds >= ENOUGH_S:
        return code if share >= 1.5 * heard.share(current) else None
    return code if share >= max(SURE, 3 * heard.share(current)) else None


def change(
    heard: Heard,
    current: str,
    covered: Collection[str],
    known: Sequence[str],
    *,
    whole: bool,
) -> str | None:
    """The language the person changed to; ``whole``: the speech is a finished sentence."""
    found = best(heard, covered)
    if found is None or found[0] == current:
        return None
    code, share = found
    if share < SURE or heard.share(current) > 0.2:
        return None
    enough = (
        heard.seconds >= ENOUGH_S
        or (heard.seconds >= SHORT_S and share >= 0.8 and base_language(code) in known)
        or (whole and heard.seconds >= WHOLE_S and share >= 0.9)
    )
    return code if enough else None


def not_covered(heard: Heard, covered: Collection[str]) -> str | None:
    """The language spoken when the engine surely cannot write it."""
    if not heard.languages or heard.seconds < ENOUGH_S:
        return None
    code, share = heard.languages[0]
    if code == "other" or share < SURE or base_language(code) in covered:
        return None
    return base_language(code)
