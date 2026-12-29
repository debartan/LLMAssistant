"""Notes are markdown files with a small front-matter block, one per note.
A recording in progress is mirrored to ``<id>.partial.md`` so a brain
restart or a lost link loses at most the last save interval."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ..util.text import slugify

PARTIAL_SUFFIX = ".partial.md"


@dataclass
class Note:
    id: str
    title: str
    date: datetime
    duration_seconds: int
    summary: str
    action_items: list[str] = field(default_factory=list)
    transcript: str = ""

    @classmethod
    def new(cls, when: datetime, duration: int, title: str, summary: str, action_items: list[str],
            transcript: str) -> "Note":
        note_id = f"{when:%Y%m%d-%H%M%S}-{slugify(title)}"
        return cls(note_id, title, when, duration, summary, list(action_items), transcript)

    def brief(self) -> dict:
        return {"id": self.id, "title": self.title, "date": self.date.strftime("%Y-%m-%d %H:%M")}

    def to_markdown(self) -> str:
        items = "\n".join(f"- {x}" for x in self.action_items) or "- (none)"
        return (
            "---\n"
            f"id: {self.id}\n"
            f"title: {self.title}\n"
            f"date: {self.date.isoformat(timespec='seconds')}\n"
            f"duration_seconds: {self.duration_seconds}\n"
            "---\n\n"
            f"# {self.title}\n\n"
            "## Summary\n\n"
            f"{self.summary.strip()}\n\n"
            "## Action items\n\n"
            f"{items}\n\n"
            "## Transcript\n\n"
            f"{self.transcript.strip()}\n"
        )

    @classmethod
    def from_markdown(cls, text: str) -> "Note":
        m = re.match(r"---\n(.*?)\n---\n", text, re.S)
        if not m:
            raise ValueError("missing front matter")
        meta: dict[str, str] = {}
        for line in m.group(1).splitlines():
            key, _, value = line.partition(":")
            meta[key.strip()] = value.strip()
        body = text[m.end():]

        def section(name: str) -> str:
            sm = re.search(rf"^## {re.escape(name)}\n\n(.*?)(?=^## |\Z)", body, re.S | re.M)
            return sm.group(1).strip() if sm else ""

        items = [ln[2:].strip() for ln in section("Action items").splitlines()
                 if ln.startswith("- ") and ln.strip() != "- (none)"]
        return cls(
            id=meta.get("id", ""),
            title=meta.get("title", "Untitled"),
            date=datetime.fromisoformat(meta.get("date", "1970-01-01T00:00:00")),
            duration_seconds=int(meta.get("duration_seconds", "0") or 0),
            summary=section("Summary"),
            action_items=items,
            transcript=section("Transcript"),
        )


@dataclass
class Partial:
    """A recording that was not finished: what was transcribed so far."""

    id: str
    started: datetime
    lines: list[str]

    @property
    def transcript(self) -> str:
        return "\n".join(self.lines).strip()


class NotesStore:
    def __init__(self, directory: str | Path) -> None:
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _safe(note_id: str) -> str:
        return re.sub(r"[^A-Za-z0-9_-]", "", note_id)

    def _path(self, note_id: str) -> Path:
        return self.dir / f"{self._safe(note_id)}.md"

    def save(self, note: Note) -> Path:
        path = self._path(note.id)
        path.write_text(note.to_markdown(), encoding="utf-8")
        return path

    def get(self, note_id: str) -> Note | None:
        path = self._path(note_id)
        if not path.is_file():
            return None
        return Note.from_markdown(path.read_text(encoding="utf-8"))

    def list(self, limit: int = 30) -> list[Note]:
        notes = []
        for path in sorted(self.dir.glob("*.md"), reverse=True):
            if path.name.endswith(PARTIAL_SUFFIX):
                continue
            try:
                notes.append(Note.from_markdown(path.read_text(encoding="utf-8")))
            except ValueError:
                continue
            if len(notes) >= limit:
                break
        return notes

    # -- partials

    def _partial_path(self, partial_id: str) -> Path:
        return self.dir / f"{self._safe(partial_id)}{PARTIAL_SUFFIX}"

    def save_partial(self, partial_id: str, started: datetime, lines: list[str]) -> Path:
        path = self._partial_path(partial_id)
        payload = {"id": partial_id, "started": started.isoformat(timespec="seconds"), "lines": list(lines)}
        path.write_text("---\n" + json.dumps(payload, ensure_ascii=False) + "\n---\n\n"
                        + "\n".join(lines) + "\n", encoding="utf-8")
        return path

    def partial(self) -> Partial | None:
        """The most recent unfinished recording, if any."""
        candidates = sorted(self.dir.glob(f"*{PARTIAL_SUFFIX}"), reverse=True)
        for path in candidates:
            try:
                text = path.read_text(encoding="utf-8")
                m = re.match(r"---\n(.*?)\n---\n", text, re.S)
                if not m:
                    continue
                payload = json.loads(m.group(1))
                return Partial(id=str(payload["id"]), started=datetime.fromisoformat(payload["started"]),
                               lines=[str(x) for x in payload.get("lines", [])])
            except (ValueError, KeyError, json.JSONDecodeError):
                continue
        return None

    def delete_partial(self, partial_id: str) -> None:
        path = self._partial_path(partial_id)
        if path.is_file():
            path.unlink()


__all__ = ["Note", "Partial", "NotesStore", "PARTIAL_SUFFIX"]
