#!/usr/bin/env python3
"""Record a real dictation session through the browser websocket path."""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
import importlib
import io
import json
import os
from pathlib import Path
import re
import sys
import random
import time
from typing import Any
from typing import AsyncIterator, Protocol
import wave


SAMPLE_RATE = 16_000
FRAME_SECONDS = 0.04
FRAME_SECONDS = 0.05
FRAME_BYTES = int(SAMPLE_RATE * FRAME_SECONDS) * 2
LANGUAGES = (
    ("fr", "Bonjour, ceci est un message."),
    ("en", "Hello, this is a message."),
    ("de", "Hallo, das ist eine Nachricht."),
)
PREAMBLES = ("silence", "noise")
PREAMBLE_SECONDS = (0.0, 0.5, 1.5)
FIRST_FINAL_WINDOW = 1.5


@dataclass(frozen=True)
class TraceCase:
    name: str
    language: str
    text: str
    preamble: str
    seconds: float


class EventSocket(Protocol):
    async def send(self, message: str | bytes) -> None:
        ...

    def __aiter__(self) -> AsyncIterator[str]:
        ...


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--cookie-file", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    return parser.parse_args(argv)


def read_cookie(path: Path) -> str:
    raw = path.read_text(encoding="utf-8")
    match = re.search(r"(?m)^\s*token\s*=\s*([^\s;]+)", raw)
    if not match:
        raise SystemExit("cookie file has no token cookie")
    return match.group(1)


def cases() -> list[TraceCase]:
    result: list[TraceCase] = []
    for language, text in LANGUAGES:
        for preamble in PREAMBLES:
            for seconds in PREAMBLE_SECONDS:
                result.append(
                    TraceCase(
                        f"{language}-{preamble}-{seconds:g}s",
                        language,
                        text,
                        preamble,
                        seconds,
                    )
                )
    return result


def pink_noise(count: int, seed: int = 0) -> bytes:
    rng = random.Random(seed)
    previous = 0.0
    output = bytearray()
    for _ in range(count):
        white = rng.uniform(-0.5, 0.5)
        previous = 0.98 * previous + 0.02 * white
        sample = max(-0.02, min(0.02, previous))
        output.extend(int(sample * 32767).to_bytes(2, "little", signed=True))
    return bytes(output)


def decode_wav(data: bytes) -> bytes:
    with wave.open(io.BytesIO(data), "rb") as audio:
        if audio.getsampwidth() != 2 or audio.getnchannels() != 1:
            raise ValueError("TTS WAV must be 16-bit mono")
        if audio.getframerate() == SAMPLE_RATE:
            return audio.readframes(audio.getnframes())
        # Linear resampling is enough for a trace; the recognition engine sees the
        # same 16 kHz stream the browser worklet produces.
        raw = audio.readframes(audio.getnframes())
        ratio = audio.getframerate() / SAMPLE_RATE
        output = bytearray()
        position = 0.0
        while int(position) < len(raw) // 2:
            sample = int.from_bytes(
                raw[int(position) * 2 : int(position) * 2 + 2], "little", signed=True
            )
            output.extend(sample.to_bytes(2, "little", signed=True))
            position += ratio
        return bytes(output)


def preamble_audio(kind: str, seconds: float) -> bytes:
    count = int(seconds * SAMPLE_RATE)
    if kind == "silence":
        return b"\0" * count * 2
    if kind == "noise":
        return pink_noise(count)
    raise ValueError(f"unknown preamble: {kind}")


def start_message() -> dict[str, Any]:
    return {
        "type": "start",
        "engine": "auto",
        "dictation_language": None,
        "scope": None,
        "chat": "",
        "privacy": "standard",
        "cleanup": True,
    }


def event_counts(events: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for event in events:
        kind = str(event.get("event", {}).get("type", "unknown"))
        counts[kind] = counts.get(kind, 0) + 1
    return dict(sorted(counts.items()))


def early_finals(events: list[dict[str, Any]]) -> list[str]:
    if not events:
        return []
    started = float(events[0]["arrival"])
    return [
        str(event["event"].get("text", ""))
        for event in events
        if event.get("event", {}).get("type") == "final"
        and float(event["arrival"]) - started <= FIRST_FINAL_WINDOW
    ]


def final_text(events: list[dict[str, Any]]) -> str:
    for event in reversed(events):
        kind = event.get("event", {}).get("type")
        if kind in {"transcript", "cleaned"}:
            return str(event["event"].get("text", ""))
    finals = [
        str(event["event"].get("text", ""))
        for event in events
        if event.get("event", {}).get("type") == "final"
    ]
    return " ".join(finals).strip()


async def synthesize(
    client: Any, base_url: str, key: str, text: str
) -> bytes:
    async with client.post(
        base_url.rstrip("/") + "/api/atlas/v1/audio/speech",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "tts", "input": text, "response_format": "wav"},
    ) as reply:
        if reply.status != 200:
            raise RuntimeError(f"TTS returned HTTP {reply.status}")
        return decode_wav(await reply.read())


async def record_case(
    base_url: str,
    cookie: str,
    case: TraceCase,
    speech: bytes,
    out: Path,
) -> list[dict[str, Any]]:
    websockets = importlib.import_module("websockets")
    preamble = preamble_audio(case.preamble, case.seconds)
    audio = preamble + speech
    url = (
        base_url.rstrip("/")
        .replace("https://", "wss://", 1)
        .replace("http://", "ws://", 1)
        + "/api/atlas/dictation/stream"
    )
    events: list[dict[str, Any]] = []
    started = time.monotonic()
    async with websockets.connect(
        url, additional_headers={"Cookie": f"token={cookie}"}
    ) as socket:
        await socket.send(json.dumps(start_message()))
        receiver = asyncio.create_task(receive_events(socket, events, started))
        for offset in range(0, len(audio), FRAME_BYTES):
            await socket.send(audio[offset : offset + FRAME_BYTES])
            await asyncio.sleep(FRAME_SECONDS)
        await socket.send(json.dumps({"type": "stop"}))
        try:
            await asyncio.wait_for(receiver, timeout=15)
        except TimeoutError:
            pass
    out.write_text(
        "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events),
        encoding="utf-8",
    )
    return events


async def receive_events(
    socket: EventSocket, events: list[dict[str, Any]], started: float
) -> None:
    async for message in socket:
        event = json.loads(message)
        events.append({"arrival": round(time.monotonic() - started, 6), "event": event})
        if event.get("type") in {"done", "error"}:
            break


async def run(args: argparse.Namespace) -> None:
    aiohttp = importlib.import_module("aiohttp")
    key = os.environ.get("ATLAS_TRACE_KEY", "")
    if not key:
        raise SystemExit("ATLAS_TRACE_KEY is required")
    cookie = read_cookie(args.cookie_file)
    args.out.mkdir(parents=True, exist_ok=True)
    timeout = aiohttp.ClientTimeout(total=120)
    async with aiohttp.ClientSession(trust_env=False, timeout=timeout) as client:
        for case in cases():
            speech = await synthesize(client, args.base_url, key, case.text)
            events = await record_case(
                args.base_url, cookie, case, speech, args.out / f"{case.name}.jsonl"
            )
            print(
                f"{case.name} | {event_counts(events)} | "
                f"{early_finals(events)} | {final_text(events)}"
            )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    asyncio.run(run(args))
    return 0


if __name__ == "__main__":
    sys.exit(main())
