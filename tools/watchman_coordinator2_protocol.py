#!/usr/bin/env python3
"""Wire-level contract shared by the native Coordinator backend and tests."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from urllib.parse import quote, unquote


PROTOCOL_VERSION = 6


def _load_build_version() -> str:
    source = Path(__file__).with_name("kotletka_coordinator_version.h")
    text = source.read_text(encoding="utf-8")
    match = re.search(
        r'^#define\s+KOTLETKA_COORDINATOR_VERSION_STRING\s+"([^"]+)"',
        text,
        re.MULTILINE,
    )
    if match is None:
        raise RuntimeError(f"coordinator version is absent from {source}")
    return match.group(1)


BRIDGE_BUILD = _load_build_version()


def encode(value: object) -> str:
    """Encode one tab/newline-safe UTF-8 protocol field."""

    if value is None:
        return ""
    return quote(str(value), safe="")


def decode(value: str) -> str:
    """Decode one percent-encoded protocol field."""

    return unquote(value)


@dataclass(frozen=True, slots=True)
class Command:
    name: str
    arguments: tuple[str, ...]
    request_id: str = ""
