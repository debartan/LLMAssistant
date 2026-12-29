"""The message catalogue: which types exist, in which direction, and where
their JSON schemas live. Used by tests to keep code, schemas and
docs/PROTOCOL.md in step."""

from __future__ import annotations

import json
import re
from importlib import resources
from pathlib import Path
from typing import Any

from . import messages as M

DEVICE_TO_BRAIN: tuple[str, ...] = (
    "hello", "ping", "pong", "ev.select", "ev.key", "ev.tap", "ev.ptt", "ev.popup",
    "ev.audio", "ev.settings", "ev.battery", "ev.local", "error",
)

BRAIN_TO_DEVICE: tuple[str, ...] = (
    "welcome", "bye", "ping", "pong", "time", "status.set", "screen.show", "list.items",
    "list.item", "list.sel", "text.append", "text.body", "text.title", "text.footer",
    "meter.set", "rec.line", "rec.lines", "rec.state", "popup.show", "popup.hide",
    "mic.start", "mic.stop", "audio.play", "audio.end", "audio.stop", "settings.set", "error",
)

ALL_TYPES: tuple[str, ...] = tuple(sorted(set(DEVICE_TO_BRAIN) | set(BRAIN_TO_DEVICE)))


def schema_dir() -> Path:
    return Path(str(resources.files("pocket_brain.protocol") / "schema"))


def schema_path(kind: str) -> Path:
    return schema_dir() / f"{kind.replace('.', '_')}.json"


def load_schema(kind: str) -> dict[str, Any]:
    return json.loads(schema_path(kind).read_text(encoding="utf-8"))


def registered_types() -> set[str]:
    return set(M.message_types())


def doc_types(protocol_md: Path) -> set[str]:
    """Backticked message names listed in section 12 of docs/PROTOCOL.md."""
    text = protocol_md.read_text(encoding="utf-8")
    start = text.find("## 12.")
    if start < 0:
        raise ValueError("PROTOCOL.md has no section 12")
    section = text[start:]
    names = set(re.findall(r"`([a-z]+(?:\.[a-z_]+)?)`", section))
    return {n for n in names if n != "t"}


def discrepancies(protocol_md: Path) -> list[str]:
    """Differences between the catalogue, the registered classes, the schema
    files and the document. Empty when everything agrees."""
    problems: list[str] = []
    registered = registered_types()
    catalogue = set(ALL_TYPES)
    for kind in sorted(catalogue - registered):
        problems.append(f"{kind}: in catalogue but no message class")
    for kind in sorted(registered - catalogue):
        problems.append(f"{kind}: message class but not in catalogue")
    for kind in sorted(catalogue):
        if not schema_path(kind).is_file():
            problems.append(f"{kind}: no schema file {schema_path(kind).name}")
    for path in sorted(schema_dir().glob("*.json")):
        kind = path.stem.replace("_", ".", 1) if "_" in path.stem else path.stem
        if kind not in catalogue:
            problems.append(f"{path.name}: schema file for unknown type")
    documented = doc_types(protocol_md)
    for kind in sorted(catalogue - documented):
        problems.append(f"{kind}: not listed in PROTOCOL.md section 12")
    for kind in sorted(documented - catalogue):
        problems.append(f"{kind}: listed in PROTOCOL.md section 12 but not in the catalogue")
    return problems
