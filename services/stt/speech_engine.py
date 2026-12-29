"""Client of the local speech engine service (infra/dictation-engine): tinyasr on a Unix socket.

The recogniser is third-party native code (https://github.com/dkaraush/tinyasr, Apache-2.0):
it runs in its own process, without network or secrets, and this module only talks to it. One
connection carries one conversation of requests, each answered by one JSON reply (the protocol
is described in infra/dictation-engine/src/main.rs). Audio is mono 16 kHz signed 16-bit PCM; it
is never stored or logged on either side.
"""

import asyncio
import contextlib
import json
import os
import stat
from dataclasses import dataclass
from typing import Any, Protocol, Self

SAMPLE_RATE = 16000
# A reply later than this means the engine is stuck: the dictation goes on elsewhere.
REPLY_SECONDS = 10.0


class EngineFailure(Exception):
    """The engine cannot go on: not running, stuck, full, or without this language."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Word:
    text: str
    start: float  # seconds from the start of the recognition
    end: float
    joined: bool = False  # written without a space before it


@dataclass(frozen=True)
class Changes:
    """What new audio changed: words now final, and the open words when they changed."""

    final: tuple[tuple[Word, ...], ...] = ()
    open: tuple[Word, ...] | None = None


@dataclass(frozen=True)
class Heard:
    """The likeliest languages of some audio, best first, and the speech it holds."""

    languages: tuple[tuple[str, float], ...] = ()
    seconds: float = 0.0

    def share(self, code: str | None) -> float:
        return dict(self.languages).get(code or "", 0.0)


class Listener(Protocol):
    languages: frozenset[str]

    async def speech(self, pcm: bytes) -> list[float]: ...
    async def identify(self, pcm: bytes) -> Heard: ...
    async def aclose(self) -> None: ...


class Recogniser(Protocol):
    async def push(self, pcm: bytes) -> Changes: ...
    async def finish(self) -> Changes: ...
    async def aclose(self) -> None: ...


class Engine(Protocol):
    async def listen(self) -> Listener: ...
    async def recognise(self, language: str) -> Recogniser: ...


def base_language(code: str) -> str:
    """The language of a code that may name a variant ("xx-Variant" is "xx")."""
    return code.split("-")[0].lower()


def written(words: tuple[Word, ...]) -> str:
    text = ""
    for word in words:
        text += ("" if word.joined or not text else " ") + word.text
    return text


def socket_path() -> str:
    return os.environ.get("ATLAS_DICTATION_TINYASR_SOCKET", "")


def available() -> bool:
    """True when the service's socket exists. A socket nobody answers fails at connection,
    and the dictation starts on the next engine."""
    try:
        return stat.S_ISSOCK(os.stat(socket_path()).st_mode)
    except OSError:
        return False


class _Connection:
    def __init__(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.reader, self.writer = reader, writer

    @classmethod
    async def open(cls) -> Self:
        try:
            return cls(
                *await asyncio.wait_for(
                    asyncio.open_unix_connection(socket_path()), REPLY_SECONDS
                )
            )
        except (OSError, TimeoutError) as exc:
            raise EngineFailure("unreachable") from exc

    async def ask(self, kind: bytes, payload: bytes = b"") -> dict[str, Any]:
        try:
            self.writer.write(kind + len(payload).to_bytes(4, "little") + payload)
            async with asyncio.timeout(REPLY_SECONDS):
                await self.writer.drain()
                size = int.from_bytes(await self.reader.readexactly(4), "little")
                reply = json.loads(await self.reader.readexactly(size))
        except (OSError, EOFError, TimeoutError, ValueError) as exc:
            raise EngineFailure("unreachable") from exc
        if not isinstance(reply, dict):
            raise EngineFailure("unreachable")
        if "error" in reply:
            raise EngineFailure(str(reply["error"]))
        return reply

    async def aclose(self) -> None:
        self.writer.close()
        with contextlib.suppress(OSError):
            await self.writer.wait_closed()


class SocketListener(_Connection):
    languages: frozenset[str] = frozenset()

    async def speech(self, pcm: bytes) -> list[float]:
        return [float(p) for p in (await self.ask(b"V", pcm))["speech"]]

    async def identify(self, pcm: bytes) -> Heard:
        reply = await self.ask(b"L", pcm)
        ranked = tuple((str(code), float(p)) for code, p in reply["languages"])
        return Heard(ranked, float(reply["speech_s"]))


def _words(items: list[Any]) -> tuple[Word, ...]:
    return tuple(Word(str(t), float(a), float(b), bool(j)) for t, a, b, j in items)


class SocketRecogniser(_Connection):
    async def _changes(self, kind: bytes, pcm: bytes = b"") -> Changes:
        reply = await self.ask(kind, pcm)
        return Changes(
            tuple(_words(sentence) for sentence in reply["final"]),
            None if reply["open"] is None else _words(reply["open"]),
        )

    async def push(self, pcm: bytes) -> Changes:
        return await self._changes(b"A", pcm)

    async def finish(self) -> Changes:
        return await self._changes(b"F")


class SocketEngine:
    async def listen(self) -> Listener:
        listener = await SocketListener.open()
        listener.languages = frozenset((await listener.ask(b"I"))["languages"])
        return listener

    async def recognise(self, language: str) -> Recogniser:
        recogniser = await SocketRecogniser.open()
        try:
            await recogniser.ask(b"O", language.encode())
        except EngineFailure:
            await recogniser.aclose()
            raise
        return recogniser
