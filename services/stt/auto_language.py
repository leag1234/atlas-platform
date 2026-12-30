"""One dictation whose language is found by listening (engine: services/stt/speech_engine.py).

The recording is kept from its first sample (in memory, for the session only). Text starts at
once in the language expected (the one of the last dictation), else at the first
identification, about 1.5 s into the speech, in the likeliest one; more speech confirms or
corrects it, and a correction recognises the audio again from where the wrong
language began: a ``revised`` event replaces the text shown since then. The same holds later:
each sentence is identified on its own speech, so a person may change language, and what was
said before the change stays (the evidence asked for is in services/stt/spoken_language.py). Two languages inside one sentence are not told apart.

A turn is not closed for good before the language is settled (``settled``): until then nothing
is written that a correction could not replace.

When the engine cannot go on (stopped, stuck, full, or a language it does not write), the
stream hands over to the next engine with the audio said since the last closed turn, so nothing
spoken is lost.
"""

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any

from services.stt import spoken_language as policy
from services.stt.speech_engine import (
    SAMPLE_RATE,
    Changes,
    Engine,
    EngineFailure,
    Heard,
    Listener,
    Recogniser,
    Word,
    base_language,
    written,
)

HOP = 512  # samples per speech probability
SPEECH_ON, SPEECH_OFF = 0.5, 0.35
PAUSE_S = 0.5  # a silence after which another sentence, or language, may start
END_SILENCE_S = 1.2  # a silence that closes a turn, as on the other engines
LEAD_S = 0.3  # audio kept before the speech that follows a pause
FIRST_LEAD_S = 1.0  # the same when no text comes before
LEAST_S = 0.3  # speech worth identifying
IDENTIFY_S = 20  # audio given to one identification, at most
SLICE = 2 * SAMPLE_RATE * 3 // 10  # bytes recognised at a time
REPLAY = 2 * SAMPLE_RATE // 2  # the same when audio is recognised again
MEMORY = 4  # sentences of closed turns still used as evidence


def said(words: tuple[Word, ...]) -> str:
    """The text of these words. The engine ends it with "..." when it expects the speaker to
    go on: a remark of its own, not something said."""
    return written(words).removesuffix("...")


@dataclass(frozen=True)
class SpeechEvent:
    """``revised``: the finals from ``start`` on are replaced by ``texts``, and the open text
    by ``text``, all at once."""

    kind: str
    text: str = ""
    time_s: float | None = None
    seconds: float | None = None
    start: int = 0
    texts: tuple[str, ...] = ()


@dataclass
class Sentence:
    """Speech between two pauses: the unit whose language is identified."""

    start: int  # its first sample
    finals: int  # finals sent before it
    before: str = ""  # text still open when it started, said before it
    speech: int = 0  # samples of speech
    language: str | None = None  # the one its text is written in
    heard: Heard | None = None
    closed: bool = False  # its turn is closed: it is evidence, its text stays


class HandOver(Exception):
    """This engine stops here: it does not write ``language``, spoken since ``since``."""

    def __init__(
        self, language: str | None = None, since: Sentence | None = None
    ) -> None:
        super().__init__(language)
        self.language, self.since = language, since


# Opens the next engine for a language (None: unknown) and says whether it is billed by the
# audio it receives.
NextEngine = Callable[[str | None], Awaitable[tuple[Any, bool]]]


class AutoLanguageStream:
    """Same surface as the other dictation streams (send, finish, events, aclose)."""

    def __init__(
        self,
        engine: Engine,
        next_engine: NextEngine,
        *,
        language: str | None = None,
        expected: str | None = None,
        known: Sequence[str] = (),
    ) -> None:
        self.engine, self.next_engine = engine, next_engine
        self.expected = expected  # what to write in until something was identified
        self.known = tuple(known)
        # The languages the person uses, and those settled in this dictation.
        self.familiar = set(self.known) | (
            {base_language(expected)} if expected else set()
        )
        self.unheard = True  # nothing was identified yet
        self.language = language  # the spoken language, once found (or the one chosen)
        self.settled = language is not None
        self.corrections = 0
        self.sent_bytes = 0
        self.speech: list[float] | None = []
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=1024)
        self.listener: Listener | None = None
        self.recogniser: Recogniser | None = None
        self.other: Any = None  # the engine that took over
        self.billed = False
        self.audio = bytearray()
        self.position = 0  # samples whose speech probability is known
        self.origin = 0  # sample where the open recognition starts
        self.finals = 0
        self.open: tuple[Word, ...] = ()
        self.sentences: list[Sentence] = []
        self.speaking = self.turn = False
        self.quiet = 0  # samples of silence since the last speech
        self.identified = 0  # speech of the evidence at its last identification
        self.ended = False

    @property
    def billed_bytes(self) -> int:
        return (
            int(self.other.sent_bytes) if self.other is not None and self.billed else 0
        )

    async def connect(self) -> None:
        self.listener = await self.engine.listen()
        if self.language is not None:
            if base_language(self.language) not in self.listener.languages:
                raise EngineFailure("language")
            self.recogniser = await self.engine.recognise(self.language)
        elif self.expected and base_language(self.expected) in self.listener.languages:
            self.recogniser = await self.engine.recognise(self.expected)
            self.language = self.expected

    async def send(self, pcm: bytes) -> None:
        self.sent_bytes += len(pcm)
        await self.queue.put(pcm)

    async def finish(self) -> None:
        await self.queue.put(None)

    async def aclose(self) -> None:
        for part in (self.recogniser, self.listener, self.other):
            if part is not None:
                with contextlib.suppress(Exception):
                    await part.aclose()
        self.audio = bytearray()

    async def _take(self) -> bytes:
        """The audio waiting, one slice at most: late audio is caught up slice by slice."""
        pcm = bytearray()
        while len(pcm) < SLICE:
            item = await self.queue.get()
            if item is None:
                self.ended = True
                break
            pcm += item
            if self.queue.empty():
                break
        return bytes(pcm)

    async def events(self) -> AsyncIterator[SpeechEvent]:
        try:
            while not self.ended:
                pcm = await self._take()
                self.audio += pcm
                async for event in self._hear(pcm):
                    yield event
            async for event in self._end():
                yield event
        except EngineFailure:
            reason = HandOver()
        except HandOver as exc:
            reason = exc
        else:
            return
        async for event in self._hand_over(reason):
            yield event

    # --- listening ---

    async def _hear(self, pcm: bytes) -> AsyncIterator[SpeechEvent]:
        assert self.listener is not None and self.speech is not None
        if self.recogniser is not None and pcm:
            for event in self._text(await self.recogniser.push(pcm)):
                yield event
        for probability in await self.listener.speech(pcm):
            self.speech.append(probability)
            self.position += HOP
            self.speaking = probability >= (SPEECH_OFF if self.speaking else SPEECH_ON)
            if not self.speaking:
                self.quiet += HOP
                continue
            if not self.sentences or self.sentences[-1].closed or self._paused():
                self._start_sentence()
            self.quiet = 0
            self.sentences[-1].speech += HOP
            if not self.turn:
                self.turn = True
                yield SpeechEvent("turn_start", time_s=self.position / SAMPLE_RATE)
        if self._due():
            async for event in self._identify():
                yield event
        if self.turn and self.quiet >= END_SILENCE_S * SAMPLE_RATE and not self.open:
            yield self._end_turn()

    def _paused(self) -> bool:
        return self.quiet >= PAUSE_S * SAMPLE_RATE

    def _start_sentence(self) -> None:
        follows = bool(self.sentences) and not self.sentences[-1].closed
        lead_s = LEAD_S if follows else FIRST_LEAD_S
        lead = min(self.quiet, int(lead_s * SAMPLE_RATE))
        start = max(0, self.position - HOP - lead)
        at = (start - self.origin) / SAMPLE_RATE
        before = said(tuple(word for word in self.open if word.start < at))
        self.sentences.append(
            Sentence(start, self.finals, before, language=self.language)
        )
        if self._evidence()[0] is self.sentences[-1]:
            self.identified = 0

    def _evidence(self) -> list[Sentence]:
        """The latest sentences not known to be written in their language, oldest first."""
        found = [self.sentences[-1]]
        for sentence in reversed(self.sentences[:-1]):
            if self._known(sentence):
                break
            found.insert(0, sentence)
        return found

    def _known(self, sentence: Sentence) -> bool:
        heard = sentence.heard
        if heard is None or not heard.languages:
            return False
        code, share = heard.languages[0]
        if code != sentence.language:
            return False
        return (
            self.settled
            or share >= policy.SURE
            and (heard.seconds >= policy.ENOUGH_S or base_language(code) in self.known)
        )

    def _due(self) -> bool:
        if not self.sentences or self.sentences[-1].closed:
            return False
        latest = self.sentences[-1]
        if self.settled and latest.heard and latest.heard.seconds >= policy.ENOUGH_S:
            if self._known(latest):
                return False  # recognised in its language: no second look
        heard = sum(sentence.speech for sentence in self._evidence())
        if any(
            self.identified < mark * SAMPLE_RATE <= heard for mark in policy.MARKS_S
        ):
            return True
        return self._paused() and heard - self.identified >= LEAST_S * SAMPLE_RATE

    async def _hear_language(self, sentences: list[Sentence]) -> Heard:
        """The language of these sentences, over the speech they hold: the engine counts the
        silence it keeps around each piece of speech, the voice detector does not."""
        assert self.listener is not None
        start = 2 * sentences[0].start
        following = self.sentences.index(sentences[-1]) + 1
        end = (
            2 * self.sentences[following].start
            if following < len(self.sentences)
            else len(self.audio)
        )
        audio = self.audio[start:end][-2 * SAMPLE_RATE * IDENTIFY_S :]
        heard = await self.listener.identify(bytes(audio))
        spoken = sum(sentence.speech for sentence in sentences) / SAMPLE_RATE
        return replace(heard, seconds=min(heard.seconds, spoken))

    async def _identify(self, *, last: bool = False) -> AsyncIterator[SpeechEvent]:
        assert self.listener is not None
        evidence = self._evidence()
        self.identified = sum(sentence.speech for sentence in evidence)
        heard = await self._hear_language(evidence)
        for sentence in evidence:
            sentence.heard = heard
        covered = self.listener.languages
        start = next(sentence for sentence in evidence if not sentence.closed)
        if self.settled and self.language is not None:
            found = policy.change(
                heard, self.language, self.familiar, whole=last or self._paused()
            )
            if found is not None:
                start = await self._first_in(found, evidence)
                if base_language(found) not in covered:
                    raise HandOver(base_language(found), start)
        else:
            elsewhere = policy.not_covered(heard, covered)
            if elsewhere is not None:
                raise HandOver(elsewhere, start)
            found = (
                policy.first_guess(heard, covered, self.known)
                if self.language is None
                else policy.correction(
                    heard,
                    self.language,
                    covered,
                    self.familiar,
                    unheard=self.unheard,
                    last=last,
                )
            )
        self.unheard = False
        if found is not None:
            async for event in self._recognise_from(start, found):
                yield event
        self.settled = self.settled or policy.settled(heard, self.familiar)
        if self.settled and self.language is not None:
            self.familiar.add(base_language(self.language))

    async def _first_in(self, language: str, evidence: list[Sentence]) -> Sentence:
        """The first sentence that by itself sounds more like the new language than like the
        current one: those before it keep their text."""
        still_open = [sentence for sentence in evidence if not sentence.closed]
        for sentence in still_open[:-1]:
            alone = await self._hear_language([sentence])
            if alone.share(language) > alone.share(self.language):
                return sentence
        return still_open[-1]

    # --- recognising ---

    async def _recognise_from(
        self, sentence: Sentence, language: str
    ) -> AsyncIterator[SpeechEvent]:
        """The audio from this sentence on, in this language, in place of what was shown."""
        recogniser = await self.engine.recognise(language)
        previous, self.recogniser = self.recogniser, recogniser
        if previous is not None:
            self.corrections += 1
            await previous.aclose()
        texts = [sentence.before] if sentence.before else []
        latest: tuple[Word, ...] = ()
        for at in range(2 * sentence.start, len(self.audio), REPLAY):
            changes = await recogniser.push(bytes(self.audio[at : at + REPLAY]))
            texts += [said(final) for final in changes.final]
            latest = latest if changes.open is None else changes.open
        self.language, self.origin, self.open = language, sentence.start, latest
        yield self._replace(sentence, texts, said(latest))
        # The later pauses belong to this sentence now: it is the first one in this language.
        at = self.sentences.index(sentence)
        sentence.speech = sum(part.speech for part in self.sentences[at:])
        sentence.finals += 1 if sentence.before else 0
        sentence.before, sentence.language = "", language
        del self.sentences[at + 1 :]

    def _replace(self, sentence: Sentence, texts: list[str], text: str) -> SpeechEvent:
        start, shown = sentence.finals, self.finals
        self.finals = start + len(texts)
        if start == shown and not texts:
            return SpeechEvent("partial", text)
        return SpeechEvent("revised", text, start=start, texts=tuple(texts))

    def _text(self, changes: Changes) -> list[SpeechEvent]:
        events = []
        for words in changes.final:
            self.finals += 1
            at = self.origin / SAMPLE_RATE + words[-1].end
            events.append(SpeechEvent("final", said(words), time_s=at))
        if changes.open is not None:
            self.open = changes.open
            events.append(SpeechEvent("partial", said(changes.open)))
        return events

    def _end_turn(self) -> SpeechEvent:
        self.turn = False
        if self.settled:
            for sentence in self.sentences:
                sentence.closed = True
            del self.sentences[:-MEMORY]
        return SpeechEvent("turn_end", time_s=self.position / SAMPLE_RATE)

    async def _end(self) -> AsyncIterator[SpeechEvent]:
        """The user stopped: the last speech is identified, then written."""
        if self.sentences and not self.sentences[-1].closed:
            heard = sum(sentence.speech for sentence in self._evidence())
            if heard > self.identified:
                async for event in self._identify(last=True):
                    yield event
        if self.recogniser is not None:
            for event in self._text(await self.recogniser.finish()):
                yield event
        if self.turn:
            yield self._end_turn()
        yield SpeechEvent("done", seconds=self.sent_bytes / 2 / SAMPLE_RATE)

    # --- another engine takes over ---

    async def _hand_over(self, reason: HandOver) -> AsyncIterator[SpeechEvent]:
        """The next engine hears what was said since the last closed turn (or since the
        language changed to one this engine does not write), then the rest."""
        since = reason.since or next(
            (part for part in self.sentences if not part.closed), None
        )
        if since is None:
            recent = max(0, len(self.audio) // 2 - SAMPLE_RATE)
            since = Sentence(recent, self.finals)
        self.other, self.billed = await self.next_engine(reason.language)
        self.settled, self.speech, self.language = True, None, reason.language
        feeding = asyncio.create_task(self._feed(since.start))
        offset, replaced = since.start / SAMPLE_RATE, False
        try:
            async for event in self.other.events():
                time_s = None if event.time_s is None else event.time_s + offset
                if event.kind in {"partial", "final"} and not replaced:
                    # What was shown stays until the new engine has text to show instead.
                    replaced = True
                    before = [since.before] if since.before else []
                    shown = event.text if event.kind == "partial" else ""
                    yield self._replace(since, before, shown)
                if event.kind in {"turn_end", "done"} and not replaced:
                    # It wrote nothing for that speech: what was shown is what is kept.
                    replaced = True
                    if self.open:
                        yield SpeechEvent("final", said(self.open))
                if event.kind == "done":
                    yield SpeechEvent("done", seconds=self.sent_bytes / 2 / SAMPLE_RATE)
                else:
                    yield SpeechEvent(event.kind, event.text, time_s=time_s)
            await feeding
        finally:
            feeding.cancel()

    async def _feed(self, start: int) -> None:
        audio, self.audio = bytes(self.audio[2 * start :]), bytearray()
        for at in range(0, len(audio), REPLAY):
            await self.other.send(audio[at : at + REPLAY])
        while not self.ended:
            pcm = await self._take()
            if pcm:
                await self.other.send(pcm)
        await self.other.finish()
