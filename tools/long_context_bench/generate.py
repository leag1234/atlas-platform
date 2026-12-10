"""Generate deterministic fictional long-conversation benchmark cases."""

from __future__ import annotations

import argparse
import json
import random
from dataclasses import dataclass
from typing import Any

MIN_TARGET = 20_000
MAX_TARGET = 300_000
MIN_MESSAGES = 20
MAX_MESSAGES = 400

_FIRST = [
    "Aldric",
    "Berenice",
    "Cato",
    "Delphine",
    "Emeric",
    "Fiora",
    "Gaspard",
    "Hesper",
]
_LAST = [
    "Ardent",
    "Bellamy",
    "Corvane",
    "Dumarais",
    "Elsworth",
    "Fairholt",
    "Giroux",
    "Halloway",
]
_TOPICS = [
    "inventory",
    "billing",
    "onboarding",
    "archive",
    "routing",
    "reporting",
    "support",
    "planning",
]
_FRENCH = [
    "Le rapport mensuel est prêt.",
    "Nous devons vérifier le tableau avant vendredi.",
    "L'équipe a validé la première version du document.",
    "Merci de relire les notes et de signaler les écarts.",
]
_ENGLISH = [
    "The monthly report is ready.",
    "We need to review the table before Friday.",
    "The team approved the first document draft.",
    "Please check the notes and flag any differences.",
]


@dataclass(frozen=True)
class BenchCase:
    case_id: str
    target_tokens: int
    messages: list[dict[str, str]]
    checker: dict[str, Any]


def estimate_tokens(text: str) -> int:
    """Return a deterministic local token estimate."""
    if not text:
        return 0
    words = len(text.split())
    punctuation = sum(text.count(char) for char in ".,;:!?()[]{}\"'`-—/")
    return max(1, words + punctuation // 4)


def _message(role: str, text: str) -> dict[str, str]:
    return {"role": role, "content": text}


def _filler_turn(rng: random.Random, index: int) -> str:
    topic = _TOPICS[index % len(_TOPICS)]
    if index % 3 == 0:
        return f"{_FRENCH[index % len(_FRENCH)]} (topic: {topic}, item {index})."
    return f"{_ENGLISH[index % len(_ENGLISH)]} (topic: {topic}, item {index})."


def _long_block(rng: random.Random, index: int, size: int) -> str:
    lines = [f"TOOL RESULT {index}", "status=ok", "source=fictional-system"]
    while sum(estimate_tokens(line) for line in lines) < size:
        number = rng.randrange(10_000, 99_999)
        lines.append(f"record {number}: {_ENGLISH[rng.randrange(len(_ENGLISH))]}")
    return "\n".join(lines)


def _long_filler(rng: random.Random, index: int, size: int) -> str:
    """Build a varied ordinary work exchange of approximately ``size`` tokens."""
    topic = _TOPICS[index % len(_TOPICS)]
    paragraphs = [f"Topic {topic}, work item {index}."]
    while sum(estimate_tokens(paragraph) for paragraph in paragraphs) < size:
        sentence_count = rng.randrange(4, 9)
        sentences = []
        for offset in range(sentence_count):
            source = _FRENCH if (index + offset) % 4 == 0 else _ENGLISH
            sentences.append(source[rng.randrange(len(source))])
        paragraphs.append(" ".join(sentences))
    return "\n\n".join(paragraphs)


def generate_case(
    case_id: str, target_tokens: int, message_count: int, seed: int
) -> BenchCase:
    """Generate one deterministic case with computable expected answers."""
    if not MIN_TARGET <= target_tokens <= MAX_TARGET:
        raise ValueError(f"target_tokens must be between {MIN_TARGET} and {MAX_TARGET}")
    if not MIN_MESSAGES <= message_count <= MAX_MESSAGES:
        raise ValueError(
            f"message_count must be between {MIN_MESSAGES} and {MAX_MESSAGES}"
        )

    rng = random.Random(f"{case_id}:{seed}")
    person = f"{rng.choice(_FIRST)} {rng.choice(_LAST)}"
    start_code = f"ARC-{rng.randrange(10_000, 99_999)}"
    middle_code = f"MID-{rng.randrange(10_000, 99_999)}"
    block_code = f"BLK-{rng.randrange(10_000, 99_999)}"
    start_number = rng.randrange(1_000, 9_999)
    middle_number = rng.randrange(1_000, 9_999)
    block_number = rng.randrange(1_000, 9_999)
    distant_a = rng.randrange(100, 999)
    distant_b = rng.randrange(100, 999)
    language_marker = "lanterne" if rng.random() < 0.5 else "compass"
    closing_token = f"CLOSE-{rng.randrange(100, 999)}"
    document_title = f"Fictional note {rng.randrange(100, 999)}"
    document_version = rng.randrange(1, 9)

    messages: list[dict[str, str]] = []
    messages.append(
        _message(
            "user",
            f"Working notes for {person}. Exact code {start_code}, amount {start_number}. "
            f"Answer in the language marked by the word {language_marker}, use at most 6 lines, "
            f"and end with {closing_token}.",
        )
    )
    messages.append(
        _message(
            "assistant",
            f"Created {document_title}, version {document_version}. It lists the first draft and open questions.",
        )
    )
    messages.append(_message("user", f"Remember the distant value A={distant_a}."))

    block_target = max(1_000, target_tokens // 8)
    filler_slots = message_count - 8
    minimum_filler_tokens = 100 * filler_slots
    if target_tokens < minimum_filler_tokens:
        raise ValueError(
            f"{message_count} messages require at least {minimum_filler_tokens} target tokens"
        )
    filler_target = max(100, (target_tokens - block_target) // filler_slots + 1)
    middle_index = max(1, filler_slots // 2)
    for index in range(filler_slots):
        if index == middle_index:
            messages.append(
                _message(
                    "user",
                    f"Middle record: code {middle_code}, amount {middle_number}.",
                )
            )
        elif index == middle_index + 1:
            messages.append(
                _message("user", f"Remember the distant value B={distant_b}.")
            )
        elif index == filler_slots - 2:
            block = _long_block(rng, index, block_target)
            block = block.replace(
                "status=ok",
                f"status=ok\nreference={block_code}\nquantity={block_number}",
                1,
            )
            messages.append(_message("tool", block))
        else:
            messages.append(
                _message(
                    "user" if index % 2 == 0 else "assistant",
                    _long_filler(rng, index, filler_target),
                )
            )

    messages.append(
        _message(
            "user",
            f"Final request: state the start code, middle code, block reference and block quantity. "
            f"Then give the sum of distant values A and B, say whether the start or middle record came first, "
            f"and update {document_title} to version {document_version + 1}. "
            f"Use the planted language marker, at most 6 lines, and end with {closing_token}.",
        )
    )

    checker = {
        "language_marker": language_marker,
        "max_lines": 6,
        "closing_token": closing_token,
        "exact_values": [start_code, middle_code, block_code, str(block_number)],
        "computed_values": [str(distant_a + distant_b)],
        "document_edit": [document_title, f"version {document_version + 1}"],
    }
    return BenchCase(case_id, target_tokens, messages, checker)


def generate_cases(
    sizes: list[int],
    cases_per_size: int,
    seed: int,
    message_counts: list[int] | None = None,
) -> list[BenchCase]:
    """Generate the requested cases, pairing each size with a message count."""
    if message_counts is None:
        message_counts = [
            min(MAX_MESSAGES, max(MIN_MESSAGES, size // 750)) for size in sizes
        ]
    if len(message_counts) != len(sizes):
        raise ValueError("message_counts must have the same length as sizes")
    cases: list[BenchCase] = []
    for size_index, (size, message_count) in enumerate(
        zip(sizes, message_counts, strict=True)
    ):
        for case_number in range(cases_per_size):
            case_id = f"long-{size}-{case_number}"
            cases.append(
                generate_case(case_id, size, message_count, seed + case_number)
            )
    return cases


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", default="20000,50000,100000,200000,300000")
    parser.add_argument("--cases-per-size", type=int, default=1)
    parser.add_argument("--seed", type=int, default=1337)
    args = parser.parse_args()
    sizes = [int(value) for value in args.sizes.split(",") if value]
    for case in generate_cases(sizes, args.cases_per_size, args.seed):
        estimate = sum(estimate_tokens(message["content"]) for message in case.messages)
        print(
            json.dumps(
                {
                    "case_id": case.case_id,
                    "messages": len(case.messages),
                    "estimated_tokens": estimate,
                }
            )
        )


if __name__ == "__main__":
    main()
