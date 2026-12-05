"""Deterministic structured-content rendering, independent of Atlas services."""

from .renderer import render
from .schema import (
    Chart,
    Content,
    PresentationOutline,
    PresentationSlide,
    Section,
    Table,
)
from .verify import Verification, VerificationError, verify

__all__ = [
    "Chart",
    "Content",
    "PresentationOutline",
    "PresentationSlide",
    "Section",
    "Table",
    "Verification",
    "VerificationError",
    "render",
    "verify",
]
