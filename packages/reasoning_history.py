"""The model's own reasoning between two tool calls, carried by the client.

The API stores nothing. An agent client sends the whole conversation again after
each tool call, and returns the reasoning items it received. A reasoning model that
loses this text has to work out its plan again before each call, and can choose the
same command again and again. The Responses API gives clients an opaque field for
this round trip (``encrypted_content``). Atlas puts the reasoning text in it, packed:
the same response already shows this text to the same client, so nothing is hidden
and nothing needs a key.
"""

import base64
import binascii
import hashlib
import zlib
from typing import Any

PREFIX = "atlas-reasoning-1."
MAX_CHARS = 262_144


def pack(text: str) -> str:
    return PREFIX + base64.urlsafe_b64encode(zlib.compress(text.encode())).decode()


def unpack(value: Any) -> str:
    """The reasoning text, or "" for a state that another provider produced."""
    if not isinstance(value, str) or not value.startswith(PREFIX):
        return ""
    try:
        packed = base64.urlsafe_b64decode(value[len(PREFIX) :].encode())
        # A bounded read: a small field must not expand without limit.
        raw = zlib.decompressobj().decompress(packed, MAX_CHARS * 4)
        return raw.decode()[:MAX_CHARS]
    except (binascii.Error, ValueError, zlib.error):
        return ""


def sign(text: str) -> str:
    """The signature of a Messages thinking block. The client shows the text and sends
    both back, so this marks a whole, unchanged Atlas block; it is not a secret."""
    return "atlas-" + hashlib.sha256(text.encode()).hexdigest()


def signed(text: str, signature: Any) -> bool:
    return isinstance(signature, str) and signature == sign(text)


def current_turn(messages: list[Any]) -> list[str]:
    """One reasoning text per message, only after the last message of the user.

    Reasoning helps inside the task in progress. Earlier turns are settled by their
    answers, and providers leave their reasoning out too.
    """
    last = max((i for i, m in enumerate(messages) if m.role == "user"), default=-1)
    return [
        (getattr(m, "reasoning_content", None) or "")
        if i > last and m.role == "assistant"
        else ""
        for i, m in enumerate(messages)
    ]


def with_reasoning(
    messages: list[dict[str, Any]], history: list[str], shape: Any
) -> list[dict[str, Any]]:
    """The messages in the shape this provider accepts; unchanged when it has none."""
    if shape not in ("thinking_part", "reasoning_content") or not any(history):
        return messages
    result = []
    for message, text in zip(messages, history, strict=True):
        if text and shape == "reasoning_content":
            message = dict(message, reasoning_content=text)
        elif text:
            content = message.get("content")
            parts = (
                content
                if isinstance(content, list)
                else [{"type": "text", "text": content}]
                if content
                else []
            )
            thinking = {
                "type": "thinking",
                "thinking": [{"type": "text", "text": text}],
            }
            message = dict(message, content=[thinking, *parts])
        result.append(message)
    return result
