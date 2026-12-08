"""Benchmark arm definitions and model-id discovery."""

from __future__ import annotations

import importlib.util
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Arm:
    arm_id: str
    model: str
    effort: str | None


def _load_routing() -> Any:
    path = Path("services/model-gateway/api_routing.py")
    spec = importlib.util.spec_from_file_location("atlas_agent_bench_routing", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load routing module: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def default_arms() -> list[Arm]:
    """Return raw and routed arms, reading routed IDs from the gateway."""
    routing = _load_routing()
    pinned = list(routing.pinned_models())
    if len(pinned) < 3:
        raise ValueError("expected at least three pinned routed models")
    return [
        Arm("atlas-code-low", "atlas-code", "low"),
        Arm("atlas-code-high", "atlas-code", "high"),
        Arm("atlas-code-ng-low", "atlas-code-ng", "low"),
        Arm("atlas-code-ng-high", "atlas-code-ng", "high"),
        *[
            Arm(f"pinned-{index + 1}", model, None)
            for index, model in enumerate(pinned[:3])
        ],
    ]


def arm_by_id(arms: list[Arm], arm_id: str) -> Arm:
    for arm in arms:
        if arm.arm_id == arm_id:
            return arm
    raise ValueError(f"unknown arm: {arm_id}")
