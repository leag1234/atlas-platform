"""Which language is being spoken: decided by listening, never before.

Identification is less sure than it looks. On the dictation set (2026-12-29), over windows of
speech taken anywhere in a recording, it named a wrong language for 12 % of those of 1.5 s, 1.6 %
of those of 3 s and one in 349 of those of 5 s; clear French was heard as Persian with a share of
0.76 over 3 s. The wrong language had a share of 0.8 only below 3 s, of 0.6 only below 5 s, and
from 3 s on it was never one the person uses. Hence three rules:

- the first answer, or the language expected, is a guess that later speech corrects, and the languages the person is known
  to use (browser, interface) settle it only when it is unsure;
- what counts is new speech, as the voice detector measured it: silence and noise never vote, and
  speech already recognised in its language is not heard again;
- a language the person uses, or already spoke in this dictation, comes back on ordinary
  evidence; any other needs more speech and a larger share.
"""

from collections.abc import Collection, Sequence

from services.stt.speech_engine import Heard, base_language

SURE = 0.6  # share of a language, familiar to the person, that is enough
SURER = 0.8  # the same for any other language
ENOUGH_S = 3.0  # seconds of speech that may settle or change the language
PLENTY_S = 5.0  # the least for a language the person never used; an answer then stands
SHORT_S = 1.5  # the least speech that may bring back a familiar language
WHOLE_S = 2.0  # the same for a finished sentence
# Speech heard at each identification: longer when the first ones did not decide.
MARKS_S = (SHORT_S, ENOUGH_S, PLENTY_S, 8.0, 12.0)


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


def settled(heard: Heard, familiar: Collection[str]) -> bool:
    """Enough was heard: from now on only a change of language changes the answer."""
    if not heard.languages or heard.seconds < ENOUGH_S:
        return False
    code, share = heard.languages[0]
    enough = SURE if base_language(code) in familiar else SURER
    return heard.seconds >= PLENTY_S or share >= enough


def correction(
    heard: Heard,
    current: str,
    covered: Collection[str],
    familiar: Collection[str] = (),
    *,
    unheard: bool = False,
    last: bool = False,
) -> str | None:
    """Another language than the current one, while the answer is not settled. ``unheard``:
    the current one was expected, nothing was identified yet; ``last``: no more speech will
    come."""
    found = best(heard, covered)
    if found is None or found[0] == current:
        return None
    code, share = found
    if base_language(current) in familiar and base_language(code) not in familiar:
        # Short speech is often heard as a language the person never used.
        enough = SURE if heard.seconds >= ENOUGH_S else SURER if last else 2.0
        return code if share >= max(enough, 3 * heard.share(current)) else None
    if unheard:
        return code if share >= 2 * heard.share(current) else None
    if heard.seconds >= ENOUGH_S:
        return code if share >= 1.5 * heard.share(current) else None
    return code if share >= max(SURE, 3 * heard.share(current)) else None


def change(
    heard: Heard, current: str, familiar: Collection[str], *, whole: bool
) -> str | None:
    """The language the person changed to, whether the engine writes it or not; ``whole``:
    the new speech is a finished sentence."""
    if not heard.languages:
        return None
    code, share = heard.languages[0]
    if code in {current, "other"} or heard.share(current) > 0.2:
        return None
    if base_language(code) not in familiar:
        return code if heard.seconds >= PLENTY_S and share >= SURER else None
    enough = (
        (heard.seconds >= ENOUGH_S and share >= SURE)
        or (heard.seconds >= WHOLE_S and share >= SURER and whole)
        or (heard.seconds >= SHORT_S and share >= 0.9)
    )
    return code if enough else None


def not_covered(heard: Heard, covered: Collection[str]) -> str | None:
    """The language spoken, before the answer is settled, when the engine surely cannot
    write it."""
    if not heard.languages or heard.seconds < ENOUGH_S:
        return None
    code, share = heard.languages[0]
    if code == "other" or share < SURER or base_language(code) in covered:
        return None
    return base_language(code)
