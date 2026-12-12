#!/usr/bin/env python3
import argparse
import os
from pathlib import Path


def registration_enabled(signup_mode: str) -> str:
    if signup_mode == "off":
        return "false"
    if signup_mode in {"invite", "open"}:
        return "true"
    raise ValueError("ATLAS_SIGNUP must be off, invite, or open")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    signup_mode = os.environ.get("ATLAS_SIGNUP", "off").lower()
    replacements = {
        "ATLAS_PUBLIC_BASE_URL": os.environ.get("ATLAS_PUBLIC_BASE_URL", ""),
        "KRATOS_DSN": os.environ.get("KRATOS_DSN", ""),
        "KRATOS_SMTP_URL": os.environ.get("KRATOS_SMTP_URL", ""),
        "KRATOS_SMTP_FROM_ADDRESS": os.environ.get("KRATOS_SMTP_FROM_ADDRESS", ""),
        "KRATOS_SECRET": os.environ.get("KRATOS_SECRET", ""),
    }
    content = args.source.read_text()
    content = content.replace(
        "${ATLAS_SIGNUP_REGISTRATION_ENABLED}", registration_enabled(signup_mode)
    )
    for name, value in replacements.items():
        content = content.replace(f"${{{name}}}", value)
    args.destination.write_text(content)


if __name__ == "__main__":
    main()
