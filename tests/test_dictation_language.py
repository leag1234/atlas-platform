"""The dictation engine that finds the language by listening: policy, stream and relay.

A fake engine stands for the service: each "audio" sample value names the language spoken, so
identification, corrections and hand-overs are exact and need no model.
"""

import asyncio
import json
import os
import tempfile
import unittest
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import numpy as np
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import realtime_transcription
from services.orchestrator import dictation
from services.orchestrator.chat_api import app
from services.stt import auto_language, speech_engine, spoken_language, streaming
from services.stt.speech_engine import Changes, EngineFailure, Heard, Word

RATE = speech_engine.SAMPLE_RATE
COVERED = frozenset({"fr", "en", "pt"})
VOICES = {"fr": 1000, "en": 2000, "sw": 3000}  # what each language "sounds" like
SILENCE = 0


def say(language: str, seconds: float) -> bytes:
    return np.full(int(seconds * RATE), VOICES[language], dtype="<i2").tobytes()


def pause(seconds: float) -> bytes:
    return bytes(2 * int(seconds * RATE))


class FakeEngine:
    """Hears one word per half second, spelled "<opened language>:<language spoken>"."""

    def __init__(self) -> None:
        self.opened: list[str] = []
        self.answers: list[Heard] = []  # scripted identifications, before the true ones
        self.crash_after: float | None = None  # seconds of audio one recognition takes
        self.identified: list[float] = []

    async def listen(self) -> "FakeListener":
        return FakeListener(self)

    async def recognise(self, language: str) -> "FakeRecogniser":
        self.opened.append(language)
        return FakeRecogniser(self, language)


class FakeListener:
    languages = COVERED

    def __init__(self, engine: FakeEngine) -> None:
        self.engine, self.rest = engine, np.zeros(0, dtype="<i2")

    async def speech(self, pcm: bytes) -> list[float]:
        self.rest = np.concatenate([self.rest, np.frombuffer(pcm, dtype="<i2")])
        whole = len(self.rest) // 512
        chunks, self.rest = self.rest[: whole * 512], self.rest[whole * 512 :]
        return [1.0 if chunk.any() else 0.0 for chunk in chunks.reshape(whole, 512)]

    async def identify(self, pcm: bytes) -> Heard:
        samples = np.frombuffer(pcm, dtype="<i2")
        voiced = samples[samples != SILENCE]
        seconds = len(voiced) / RATE
        self.engine.identified.append(seconds)
        if self.engine.answers:
            answer = self.engine.answers.pop(0)
            return Heard(answer.languages, seconds)
        # As the real one does, the language heard most takes nearly everything.
        parts = {code: float((voiced == v).mean()) ** 3 for code, v in VOICES.items()}
        total = sum(parts.values())
        shares = [(code, part / total) for code, part in parts.items() if part]
        return Heard(tuple(sorted(shares, key=lambda item: -item[1])), seconds)

    async def aclose(self) -> None:
        return None


class FakeRecogniser:
    def __init__(self, engine: FakeEngine, language: str) -> None:
        self.engine, self.language = engine, language
        self.samples = np.zeros(0, dtype="<i2")
        self.done = 0  # samples before the open sentence

    def words(self) -> tuple[Word, ...]:
        names = {value: code for code, value in VOICES.items()}
        half = RATE // 2
        found = []
        for at in range(self.done, len(self.samples) - half + 1, half):
            part = self.samples[at : at + half]
            voiced = part[part != SILENCE]
            if len(voiced) * 2 > half:
                name = names[int(np.median(voiced))]
                found.append(
                    Word(f"{self.language}:{name}", at / RATE, (at + half) / RATE)
                )
        return tuple(found)

    async def push(self, pcm: bytes) -> Changes:
        self.samples = np.concatenate([self.samples, np.frombuffer(pcm, dtype="<i2")])
        crash = self.engine.crash_after
        if crash is not None and len(self.samples) > crash * RATE:
            raise EngineFailure("unreachable")
        words = self.words()
        tail = self.samples[-int(0.9 * RATE) :]
        if words and len(tail) == int(0.9 * RATE) and not tail.any():
            self.done = len(self.samples)
            return Changes((words,), ())
        return Changes((), words)

    async def finish(self) -> Changes:
        words = self.words()
        return Changes((words,), ()) if words else Changes((), ())

    async def aclose(self) -> None:
        return None


class FakeNext:
    """The engine that takes over: writes how many seconds it was given."""

    def __init__(self) -> None:
        self.sent_bytes = 0
        self.finished = asyncio.Event()

    async def send(self, pcm: bytes) -> None:
        self.sent_bytes += len(pcm)

    async def finish(self) -> None:
        self.finished.set()

    async def events(self) -> AsyncIterator[streaming.LocalEvent]:
        yield streaming.LocalEvent("turn_start", time_s=0.0)
        await self.finished.wait()
        yield streaming.LocalEvent("final", f"next {self.sent_bytes / 2 / RATE:.1f}s")
        yield streaming.LocalEvent("done", seconds=1.0)

    async def aclose(self) -> None:
        return None


class Screen:
    """What the person sees: the browser's handling of the events."""

    def __init__(self) -> None:
        self.finals: list[str] = []
        self.open = ""
        self.history: list[str] = []
        self.kinds: list[str] = []

    def show(self, event: Any) -> None:
        self.kinds.append(event.kind)
        if event.kind == "partial":
            self.open = event.text
        elif event.kind == "final":
            self.finals.append(event.text)
            self.open = ""
        elif event.kind == "revised":
            self.finals[event.start :] = event.texts
            self.open = event.text
        self.history.append(self.text)

    @property
    def text(self) -> str:
        return " ".join(filter(None, [*self.finals, self.open]))


def dictate(
    engine: FakeEngine, *audio: bytes, known: tuple[str, ...] = (), **options: Any
) -> tuple[Screen, auto_language.AutoLanguageStream, list[str | None]]:
    asked: list[str | None] = []

    async def next_engine(language: str | None) -> tuple[Any, bool]:
        asked.append(language)
        return FakeNext(), True

    async def run() -> tuple[Screen, auto_language.AutoLanguageStream]:
        stream = auto_language.AutoLanguageStream(
            engine, next_engine, known=known, **options
        )
        await stream.connect()

        async def speak() -> None:
            for part in audio:
                for at in range(0, len(part), 1600):
                    await stream.send(part[at : at + 1600])
            await stream.finish()

        speaking = asyncio.create_task(speak())
        screen = Screen()
        async for event in stream.events():
            screen.show(event)
        await speaking
        return screen, stream

    screen, stream = asyncio.run(run())
    return screen, stream, asked


class WordsTests(unittest.TestCase):
    def test_the_engine_s_own_ellipsis_is_not_written(self) -> None:
        words = (Word("Je", 0.0, 0.2), Word("pense...", 0.2, 0.6))
        self.assertEqual(auto_language.said(words), "Je pense")
        joined = (Word("ab", 0.0, 0.2), Word("cd", 0.2, 0.4, joined=True))
        self.assertEqual(auto_language.said(joined), "abcd")


class PolicyTests(unittest.TestCase):
    def heard(self, seconds: float, **shares: float) -> Heard:
        ranked = sorted(shares.items(), key=lambda item: -item[1])
        return Heard(tuple(ranked), seconds)

    def test_the_languages_of_the_person_only_settle_an_unsure_guess(self) -> None:
        guess = spoken_language.first_guess
        unsure = self.heard(1.5, pt=0.3, fr=0.2)
        self.assertEqual(guess(unsure, COVERED, ()), "pt")
        self.assertEqual(guess(unsure, COVERED, ("fr",)), "fr")
        # Not when it is hardly heard at all, and never against a sure answer.
        self.assertEqual(
            guess(self.heard(1.5, pt=0.4, fr=0.05), COVERED, ("fr",)), "pt"
        )
        self.assertEqual(guess(self.heard(1.5, en=0.7, fr=0.3), COVERED, ("fr",)), "en")
        self.assertEqual(guess(unsure, COVERED, ("sw",)), "pt")

    def test_short_speech_never_replaces_a_familiar_language_by_an_unknown_one(
        self,
    ) -> None:
        def corrected(heard: Heard, **options: bool) -> str | None:
            return spoken_language.correction(
                heard, "fr", COVERED, {"fr", "en"}, **options
            )

        self.assertIsNone(corrected(self.heard(1.5, pt=0.9, fr=0.02)))
        self.assertIsNone(corrected(self.heard(1.5, pt=0.9, fr=0.02), unheard=True))
        self.assertEqual(corrected(self.heard(3.0, pt=0.7, fr=0.1)), "pt")
        self.assertIsNone(corrected(self.heard(3.0, pt=0.5, fr=0.1)))
        # No more speech will come: a sure answer is the best there is.
        self.assertEqual(corrected(self.heard(1.5, pt=0.9), last=True), "pt")
        # Between two languages of the person, what was only expected gives way at once.
        self.assertIsNone(corrected(self.heard(1.5, en=0.5, fr=0.2)))
        self.assertEqual(corrected(self.heard(1.5, en=0.5, fr=0.2), unheard=True), "en")
        self.assertIsNone(corrected(self.heard(1.5, en=0.3, fr=0.2), unheard=True))

    def test_a_language_no_model_writes_is_named_only_when_sure(self) -> None:
        elsewhere = spoken_language.not_covered
        self.assertEqual(elsewhere(self.heard(3.0, sw=0.8), COVERED), "sw")
        self.assertIsNone(elsewhere(self.heard(3.0, sw=0.7), COVERED))
        self.assertIsNone(elsewhere(self.heard(1.5, sw=0.8), COVERED))
        self.assertIsNone(elsewhere(self.heard(3.0, sw=0.5, fr=0.4), COVERED))
        self.assertIsNone(elsewhere(self.heard(3.0, fr=0.8), COVERED))
        self.assertIsNone(elsewhere(self.heard(6.0, other=0.9), COVERED))

    def change(self, heard: Heard, *familiar: str, whole: bool = False) -> str | None:
        return spoken_language.change(heard, "fr", {"fr", *familiar}, whole=whole)

    def test_a_familiar_language_comes_back_on_ordinary_evidence(self) -> None:
        change = self.change
        self.assertEqual(change(self.heard(3.0, en=0.7, fr=0.1), "en"), "en")
        self.assertIsNone(change(self.heard(3.0, en=0.6, fr=0.3), "en"))
        self.assertIsNone(change(self.heard(1.6, en=0.85), "en"))
        self.assertEqual(change(self.heard(1.6, en=0.94), "en"), "en")
        self.assertIsNone(change(self.heard(2.1, en=0.85), "en"))
        self.assertEqual(change(self.heard(2.1, en=0.85), "en", whole=True), "en")
        self.assertIsNone(change(self.heard(1.4, en=0.99), "en", whole=True))

    def test_any_other_language_needs_more_speech_and_a_larger_share(self) -> None:
        change = self.change
        for heard in (
            self.heard(3.7, pt=0.61, fr=0.04),
            self.heard(3.7, pt=0.99),
            self.heard(9.0, pt=0.75, fr=0.04),
            self.heard(9.0, other=0.95),
        ):
            self.assertIsNone(change(heard, "en", whole=True), heard)
        self.assertEqual(change(self.heard(5.0, pt=0.85, fr=0.04), "en"), "pt")
        self.assertEqual(change(self.heard(5.0, sw=0.85)), "sw")  # not covered either

    def test_an_answer_is_settled_sooner_in_a_familiar_language(self) -> None:
        settled = spoken_language.settled
        self.assertTrue(settled(self.heard(3.0, fr=0.65), {"fr"}))
        self.assertFalse(settled(self.heard(3.0, fr=0.65), set()))
        self.assertTrue(settled(self.heard(3.0, fr=0.85), set()))
        self.assertFalse(settled(self.heard(2.9, fr=0.99), {"fr"}))
        self.assertTrue(settled(self.heard(5.0, fr=0.4), set()))
        self.assertFalse(settled(Heard((), 9.0), set()))


class StreamTests(unittest.TestCase):
    def test_a_wrong_first_guess_is_replaced_by_the_whole_audio_again(self) -> None:
        engine = FakeEngine()
        engine.answers = [Heard((("pt", 0.94), ("fr", 0.03)))]
        screen, stream, asked = dictate(engine, say("fr", 5), pause(1.5))
        self.assertEqual(engine.opened, ["pt", "fr"])
        self.assertTrue(any("pt:fr" in text for text in screen.history))
        # Every word said since the start, in the right language, and nothing else.
        self.assertEqual(screen.text.split(), ["fr:fr"] * 10)
        self.assertEqual((stream.language, stream.corrections), ("fr", 1))
        self.assertEqual(asked, [])

    def test_the_expected_language_is_written_before_anything_is_identified(
        self,
    ) -> None:
        engine = FakeEngine()
        screen, stream, _ = dictate(engine, say("fr", 1), expected="fr")
        self.assertEqual((engine.opened, stream.corrections), (["fr"], 0))
        self.assertEqual(set(screen.text.split()), {"fr:fr"})

    def test_a_wrong_expectation_leaves_nothing_in_the_text(self) -> None:
        engine = FakeEngine()
        screen, stream, _ = dictate(
            engine, say("fr", 5), pause(1.5), known=("fr",), expected="en"
        )
        self.assertEqual(engine.opened, ["en", "fr"])
        self.assertEqual(screen.text.split(), ["fr:fr"] * 10)
        self.assertEqual(stream.language, "fr")
        # One the engine does not write is ignored: it starts by listening.
        engine = FakeEngine()
        screen, stream, _ = dictate(engine, say("fr", 4), expected="xx")
        self.assertEqual(engine.opened, ["fr"])

    def test_text_already_closed_by_the_engine_is_corrected_too(self) -> None:
        engine = FakeEngine()
        engine.answers = [Heard((("pt", 0.9),))]
        screen, stream, _ = dictate(
            engine, say("fr", 2), pause(1.5), say("fr", 3), pause(1.5)
        )
        self.assertIn("pt:fr pt:fr pt:fr pt:fr", screen.history)
        self.assertNotIn("pt", screen.text)
        self.assertEqual(len(screen.text.split()), 10)
        self.assertIn("revised", screen.kinds)

    def test_nothing_is_settled_before_enough_speech(self) -> None:
        _, stream, _ = dictate(FakeEngine(), say("fr", 2), pause(1.5))
        self.assertFalse(stream.settled)
        _, stream, _ = dictate(FakeEngine(), say("fr", 3.2), pause(1.5))
        self.assertTrue(stream.settled)

    def test_the_language_may_change_and_what_was_said_before_stays(self) -> None:
        for gap in (1.0, 2.0):
            with self.subTest(gap=gap):
                engine = FakeEngine()
                screen, stream, _ = dictate(
                    engine,
                    *(say("fr", 7), pause(gap), say("en", 6), pause(gap)),
                    *(say("en", 4), pause(1.5)),
                )
                # What was said before is never heard again as evidence against it.
                self.assertEqual(engine.opened, ["fr", "en"])
                self.assertEqual(screen.text.split(), ["fr:fr"] * 14 + ["en:en"] * 20)
                self.assertEqual(stream.language, "en")

    def test_a_sentence_misheard_as_an_unfamiliar_language_changes_nothing(
        self,
    ) -> None:
        # The case seen through the real page: clear speech in the language of the
        # dictation, two short sentences, heard as another one.
        engine = FakeEngine()
        engine.answers = [
            Heard((("fr", 0.9),)),
            Heard((("fr", 0.9),)),
            Heard((("pt", 0.85), ("fr", 0.04))),
            Heard((("pt", 0.61), ("fr", 0.04))),
        ]
        screen, stream, asked = dictate(
            engine,
            *(say("fr", 3.2), pause(0.8), say("fr", 1.6), pause(0.8), say("fr", 1.6)),
            pause(4),
            known=("en",),
        )
        self.assertEqual(engine.answers, [])
        self.assertEqual((engine.opened, asked), (["fr"], []))
        self.assertEqual((stream.language, stream.corrections), ("fr", 0))
        self.assertEqual({word for word in screen.text.split()}, {"fr:fr"})

    def test_only_new_speech_votes(self) -> None:
        # The engine counts silence it kept around the speech; long pauses and noise the
        # voice detector does not take for speech must not add up to a change.
        class Padding(FakeListener):
            async def identify(self, pcm: bytes) -> Heard:
                heard = await super().identify(pcm)
                if len(self.engine.identified) > 2:  # once the language is settled
                    return Heard((("pt", 0.99),), len(pcm) / 2 / RATE)
                return heard

        class Padded(FakeEngine):
            async def listen(self) -> FakeListener:
                return Padding(self)

        engine = Padded()
        sentences = (say("fr", 1), pause(4)) * 2
        _, stream, _ = dictate(engine, say("fr", 3.4), pause(2), *sentences)
        self.assertEqual((engine.opened, stream.language), (["fr"], "fr"))

    def test_the_text_before_a_change_stays_even_when_its_language_was_unsure(
        self,
    ) -> None:
        engine = FakeEngine()
        engine.answers = [
            Heard((("fr", 0.9),)),
            Heard((("fr", 0.9),)),
            Heard((("pt", 0.5), ("fr", 0.3))),  # the second sentence, unsure
            Heard((("pt", 0.5), ("fr", 0.3))),
        ]
        screen, _, _ = dictate(
            engine,
            *(say("fr", 3.2), pause(0.8), say("fr", 1.8), pause(0.8), say("en", 7)),
            pause(1.5),
            known=("en",),
        )
        self.assertEqual(engine.opened, ["fr", "en"])
        words = screen.text.split()
        self.assertEqual(words, sorted(words, reverse=True))  # all French, then English
        self.assertNotIn("en:fr", words)
        self.assertNotIn("fr:en", words)

    def test_a_very_short_utterance_is_written_at_stop(self) -> None:
        engine = FakeEngine()
        engine.answers = [Heard((("pt", 0.2), ("en", 0.15)))]
        screen, _, _ = dictate(engine, say("en", 1), known=("en",))
        self.assertEqual(screen.text.split(), ["en:en"] * 2)
        self.assertEqual(screen.kinds[-2:], ["turn_end", "done"])

    def test_silence_writes_nothing(self) -> None:
        engine = FakeEngine()
        screen, _, _ = dictate(engine, pause(3))
        self.assertEqual((screen.text, engine.opened), ("", []))
        self.assertEqual(screen.kinds, ["done"])

    def test_a_language_the_engine_lacks_goes_on_elsewhere_with_its_audio(self) -> None:
        screen, stream, asked = dictate(FakeEngine(), say("sw", 6), pause(1))
        self.assertEqual(asked, ["sw"])
        self.assertEqual(screen.text, "next 7.0s")  # from the first sample
        self.assertEqual(stream.billed_bytes, 7 * 2 * RATE)

    def test_a_crash_goes_on_elsewhere_from_the_last_closed_turn(self) -> None:
        engine = FakeEngine()
        engine.crash_after = 8
        screen, stream, asked = dictate(
            engine, say("fr", 4), pause(2), say("fr", 4), pause(1)
        )
        self.assertEqual(asked, [None])
        first, _, second = screen.text.partition(" next ")
        self.assertEqual(first.split(), ["fr:fr"] * 8)
        # The second sentence (4 s), the pause after it (1 s) and the lead before it.
        self.assertAlmostEqual(float(second.rstrip("s")), 6, delta=0.1)

    def test_what_was_shown_is_kept_when_the_next_engine_writes_nothing(self) -> None:
        class Mute(FakeNext):
            async def events(self) -> AsyncIterator[streaming.LocalEvent]:
                await self.finished.wait()
                yield streaming.LocalEvent("done", seconds=1.0)

        engine = FakeEngine()
        engine.crash_after = 3
        with patch.dict(globals(), {"FakeNext": Mute}):
            screen, _, _ = dictate(engine, say("fr", 5))
        self.assertIn("fr:fr fr:fr", screen.text)

    def test_a_chosen_language_is_used_from_the_first_word(self) -> None:
        engine = FakeEngine()
        screen, _, _ = dictate(engine, say("fr", 1), language="fr")
        self.assertEqual((engine.opened, screen.text), (["fr"], "fr:fr fr:fr"))


async def signed_in(token: str) -> dict[str, str]:
    return {"id": "user-1", "email": "member@example.test"}


class FakeCloud(FakeNext):
    instances: list["FakeCloud"] = []

    def __init__(self) -> None:
        super().__init__()
        FakeCloud.instances.append(self)

    async def connect(self, **options: object) -> None:
        return None

    async def events(self) -> AsyncIterator[Any]:
        await self.finished.wait()
        yield realtime_transcription.ProviderEvent("delta", "cloud text")
        yield realtime_transcription.ProviderEvent("done", seconds=1.0)


class RelayTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "ATLAS_REALTIME_DICTATION": "1",
                    "ATLAS_DICTATION_ENGINES": "tinyasr,local,cloud",
                    "ATLAS_DATA_DIR": directory,
                    "ATLAS_CONVERSATION_PRIVACY_DB": str(Path(directory) / "p.sqlite"),
                    "ATLAS_USER_DAILY_EUR": "5",
                    "MISTRAL_API_KEY": "test-key",
                    "ATLAS_DICTATION_FINAL_PASS": "off",
                },
            )
        )
        for name in ("ATLAS_PROJECT_ORIGIN", "ATLAS_DICTATION_CLEANUP"):
            os.environ.pop(name, None)
        self.engine = FakeEngine()
        FakeCloud.instances = []
        for target, name, value in (
            (dictation, "token_user", signed_in),
            (dictation, "tinyasr_running", lambda: True),
            (dictation, "local_installed", lambda: False),
            (speech_engine, "SocketEngine", lambda: self.engine),
            (realtime_transcription, "ProviderStream", FakeCloud),
        ):
            self.enterContext(patch.object(target, name, value))
        self.client = self.enterContext(TestClient(app))
        self.addCleanup(dictation._tinyasr.clear)

    def dictate(self, *audio: bytes, **start: object) -> list[dict[str, Any]]:
        self.client.cookies.set("token", "good")
        received: list[dict[str, Any]] = []
        with self.client.websocket_connect(
            "/api/atlas/dictation/stream", headers={"origin": "http://testserver"}
        ) as socket:
            socket.send_text(json.dumps({"type": "start"} | start))
            for part in audio:
                for at in range(0, len(part), 16000):
                    socket.send_bytes(part[at : at + 16000])
            socket.send_text(json.dumps({"type": "stop"}))
            while not received or received[-1]["type"] not in {"done", "error"}:
                try:
                    received.append(json.loads(socket.receive_text()))
                except WebSocketDisconnect:
                    break
        return received

    def test_a_corrected_language_reaches_the_browser_in_one_message(self) -> None:
        self.engine.answers = [Heard((("pt", 0.9),))]
        result = self.dictate(say("fr", 4), languages=["en-GB", "xx", 3, None])
        self.assertEqual(result[0]["engine"], "tinyasr")
        revised = [m for m in result if m["type"] == "revised"]
        self.assertEqual(len(revised) + len(self.engine.opened), 2 + len(revised))
        self.assertEqual(self.engine.opened, ["pt", "fr"])
        finals = [m["text"] for m in result if m["type"] == "final"]
        self.assertEqual(" ".join(finals).split(), ["fr:fr"] * 8)
        self.assertEqual(result[-1]["cost_eur"], "0")
        self.assertEqual(dictation._tinyasr, set())

    def test_the_language_settled_by_listening_is_told_and_expected_next(self) -> None:
        self.assertEqual(self.dictate(say("fr", 4))[-1]["language"], "fr")
        self.engine.opened.clear()
        short = self.dictate(say("fr", 1), expected_language="fr")
        self.assertEqual(self.engine.opened, ["fr"])
        # Too short to know: nothing to remember.
        self.assertIsNone(short[-1]["language"])
        self.assertEqual(
            self.dictate(say("fr", 4), expected_language=7)[-1]["type"], "done"
        )

    def test_a_crash_goes_on_with_the_cloud_engine_at_the_standard_level(self) -> None:
        self.engine.crash_after = 2
        result = self.dictate(say("fr", 4))
        kinds = [m["type"] for m in result]
        self.assertIn({"type": "engine", "engine": "cloud", "audio_out": True}, result)
        self.assertEqual(result[-1]["type"], "done")
        self.assertIn("cloud text", json.dumps(result))
        self.assertLess(kinds.index("engine"), kinds.index("done"))
        # Billed: the audio the cloud engine received, all of it.
        self.assertEqual(FakeCloud.instances[0].sent_bytes, 4 * 2 * RATE)
        self.assertEqual(result[-1]["cost_eur"], "0.000667")

    def test_no_audio_leaves_atlas_at_the_stricter_levels(self) -> None:
        for level in ("strict", "enhanced"):
            for cause in ("crash", "language", "down"):
                with self.subTest(level=level, cause=cause):
                    self.engine.crash_after = 2 if cause == "crash" else None
                    voice = "sw" if cause == "language" else "fr"

                    async def down() -> Any:
                        raise EngineFailure("unreachable")

                    listen = down if cause == "down" else self.engine.listen
                    with patch.object(self.engine, "listen", listen):
                        result = self.dictate(say(voice, 5), privacy=level)
                    self.assertEqual(result[-1]["type"], "error")
                    self.assertEqual(result[-1]["code"], "engine_unavailable")
                    self.assertEqual(FakeCloud.instances, [])

    def test_the_owned_engine_takes_over_at_the_strict_level(self) -> None:
        async def opened(engine: str, language: str | None, delay_ms: int) -> Any:
            self.assertEqual(engine, "local")
            return FakeNext()

        self.engine.crash_after = 2
        with (
            patch.object(dictation, "local_installed", lambda: True),
            patch.object(dictation, "open_stream", opened),
        ):
            result = self.dictate(say("fr", 4), privacy="strict")
        self.assertEqual(result[-1]["type"], "done")
        self.assertIn({"type": "final", "index": 0, "text": "next 4.0s"}, result)
        self.assertEqual(dictation._local, set())

    def test_an_engine_that_is_down_or_full_is_skipped_at_the_start(self) -> None:
        with patch.object(dictation, "tinyasr_running", lambda: False):
            self.assertEqual(self.dictate(say("fr", 1))[0]["engine"], "cloud")
        dictation._tinyasr.update({"a", "b", "c", "d"})
        with patch.dict(os.environ, {"ATLAS_DICTATION_TINYASR_MAX_SESSIONS": "4"}):
            self.assertEqual(self.dictate(say("fr", 1))[0]["engine"], "cloud")
            strict = self.dictate(say("fr", 1), privacy="strict")
        self.assertEqual(strict[0]["code"], "engine_unavailable")

        async def down() -> Any:
            raise EngineFailure("unreachable")

        dictation._tinyasr.clear()
        with patch.object(self.engine, "listen", down):
            ready = self.dictate(say("fr", 1))[0]
        self.assertEqual((ready["type"], ready["engine"]), ("ready", "cloud"))
        self.assertTrue(ready["fallback"])

    def test_no_piece_is_written_while_the_language_may_be_corrected(self) -> None:
        class Stream:
            settled = False

        limits = dictation.Limits.current()
        session = dictation.Session(
            object(),  # type: ignore[arg-type]
            "user-1",
            {},
            limits,
            engine="tinyasr",
            privacy="strict",
        )
        session.stream = Stream()  # type: ignore[assignment]
        session.audio.extend(pause(2))
        session.commit()
        self.assertEqual(session.pieces, [])
        # Settled just after that pause: its sentence is still open to a correction.
        session.may_commit, Stream.settled = False, True
        session.commit()
        self.assertEqual(session.pieces, [])

    def test_the_text_of_this_engine_is_not_transcribed_again_in_strict(self) -> None:
        with (
            patch.dict(os.environ, {"ATLAS_DICTATION_FINAL_PASS": "on"}),
            patch.object(dictation, "local_installed", lambda: True),
            patch.object(dictation, "batch_configured", lambda: True),
        ):
            choose = dictation.final_pass_engine
            self.assertIsNone(choose("strict", "tinyasr"))
            self.assertEqual(choose("strict", "local"), "local")
            self.assertEqual(choose("standard", "tinyasr"), "batch")

    def test_revised_segments_keep_their_numbers(self) -> None:
        sent: list[dict[str, Any]] = []

        async def run() -> dictation.Session:
            session = dictation.Session(
                object(),  # type: ignore[arg-type]
                "user-1",
                {},
                dictation.Limits.current(),
                engine="tinyasr",
                privacy="standard",
            )

            async def emit(message: dict[str, Any]) -> None:
                sent.append(message)

            events = [
                auto_language.SpeechEvent("final", "Un."),
                auto_language.SpeechEvent("final", "Euh"),  # a hesitation: not sent
                auto_language.SpeechEvent("final", "Dos."),
                auto_language.SpeechEvent(
                    "revised", "trois", start=2, texts=("Deux.",)
                ),
                auto_language.SpeechEvent("final", "Trois."),
            ]

            class Stream:
                async def events(self) -> AsyncIterator[Any]:
                    for event in events:
                        yield event

            with patch.object(session, "emit", emit):
                await session.relay(Stream())  # type: ignore[arg-type]
            return session

        session = asyncio.run(run())
        self.assertEqual(session.finals, ["Un.", "Deux.", "Trois."])
        self.assertIn(
            {"type": "revised", "from": 1, "texts": ["Deux."], "partial": "trois"}, sent
        )
        self.assertEqual(sent[-1], {"type": "final", "index": 2, "text": "Trois."})


class ProtocolTests(unittest.TestCase):
    """The client against a small server that speaks the service's protocol."""

    def run_client(self, replies: list[object], use: Any) -> tuple[Any, list[bytes]]:
        requests: list[bytes] = []

        async def answer(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            try:
                while True:
                    head = await reader.readexactly(5)
                    size = int.from_bytes(head[1:], "little")
                    requests.append(head[:1] + await reader.readexactly(size))
                    if not replies:
                        break
                    body = json.dumps(replies.pop(0)).encode()
                    writer.write(len(body).to_bytes(4, "little") + body)
            except asyncio.IncompleteReadError:
                pass
            writer.close()

        async def run(path: str) -> Any:
            async with await asyncio.start_unix_server(answer, path):
                self.assertTrue(speech_engine.available())
                return await use(speech_engine.SocketEngine())

        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "engine.sock")
            with patch.dict(os.environ, {"ATLAS_DICTATION_TINYASR_SOCKET": path}):
                return asyncio.run(run(path)), requests

    def test_requests_and_replies(self) -> None:
        async def use(engine: speech_engine.SocketEngine) -> Any:
            listener = await engine.listen()
            heard = await listener.identify(b"\1\0")
            recogniser = await engine.recognise("fr")
            changes = await recogniser.push(b"\2\0")
            await recogniser.aclose()
            await listener.aclose()
            return listener.languages, heard, changes

        words = [["Bonjour", 0.1, 0.5, False], ["Atlas", 0.5, 0.9, False]]
        (languages, heard, changes), requests = self.run_client(
            [
                {"languages": ["fr", "de"], "version": 10},
                {"languages": [["fr", 0.9]], "speech_s": 1.2},
                {"language": "fr"},
                {"final": [words], "open": None},
            ],
            use,
        )
        self.assertEqual(languages, {"fr", "de"})
        self.assertEqual((heard.share("fr"), heard.seconds), (0.9, 1.2))
        self.assertEqual(speech_engine.written(changes.final[0]), "Bonjour Atlas")
        self.assertIsNone(changes.open)
        self.assertEqual(requests, [b"I", b"L\1\0", b"Ofr", b"A\2\0"])

    def test_a_refusal_and_a_lost_service_are_failures(self) -> None:
        async def use(engine: speech_engine.SocketEngine) -> list[str]:
            codes = []
            for _ in range(2):
                try:
                    await engine.recognise("fr")
                except EngineFailure as failure:
                    codes.append(failure.code)
            return codes

        codes, _ = self.run_client([{"error": "busy"}], use)
        self.assertEqual(codes, ["busy", "unreachable"])

    def test_without_a_socket_the_engine_is_not_available(self) -> None:
        for path in ("", "/nonexistent/engine.sock", __file__):
            with patch.dict(os.environ, {"ATLAS_DICTATION_TINYASR_SOCKET": path}):
                self.assertFalse(speech_engine.available())


if __name__ == "__main__":
    unittest.main()
