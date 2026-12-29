"""The ``Link`` interface every transport implements.

A link carries two kinds of messages in each direction, ordered and
reliable: JSON objects and binary audio messages (docs/PROTOCOL.md
section 1). Nothing above a link may know whether it is a WebSocket, a BLE
connection or an in-memory queue in a test.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, AsyncIterator, Protocol, runtime_checkable

from ..protocol import limits as L
from ..protocol.messages import json_depth


class LinkClosed(Exception):
    """The peer went away (or ``close()`` was called)."""


@dataclass
class Incoming:
    """One received message. Exactly one of ``json`` and ``audio`` is set,
    unless the text was not valid JSON: then ``error`` is ``"bad_json"``,
    ``detail`` says why and ``raw`` holds the text so the session can
    report it."""

    json: dict[str, Any] | None = None
    audio: bytes | None = None
    raw: str | None = None
    error: str | None = None
    detail: str | None = None

    @property
    def kind(self) -> str:
        if self.audio is not None:
            return "audio"
        if self.error:
            return "error"
        return "json"


def parse_text(text: str) -> Incoming:
    """Turn a received text frame into an ``Incoming``."""
    try:
        obj = json.loads(text)
    except (ValueError, RecursionError):
        # JSONDecodeError is a ValueError; CPython's scanner raises
        # RecursionError (a RuntimeError) on deeply nested input.
        return Incoming(raw=text, error="bad_json", detail="not valid JSON")
    if not isinstance(obj, dict):
        return Incoming(raw=text, error="bad_json", detail="not a JSON object")
    if json_depth(obj) > L.MAX_JSON_DEPTH:
        # Section 9: the device bounds nesting the same way, before parsing.
        return Incoming(raw=text, error="bad_json", detail=f"nesting deeper than {L.MAX_JSON_DEPTH}")
    return Incoming(json=obj)


def dump_json(msg: dict[str, Any]) -> str:
    return json.dumps(msg, separators=(",", ":"), ensure_ascii=False)


@runtime_checkable
class Link(Protocol):
    """Ordered, reliable, bidirectional message link."""

    @property
    def peer(self) -> str: ...

    async def send_json(self, msg: dict[str, Any]) -> None: ...

    async def send_audio(self, data: bytes) -> None: ...

    def __aiter__(self) -> AsyncIterator[Incoming]: ...

    async def __anext__(self) -> Incoming: ...

    async def close(self) -> None: ...


@dataclass(frozen=True)
class AudioProfile:
    """How a transport wants speaker audio paced (PROTOCOL.md sections 6
    and 10). A link may expose one as ``audio_profile``; absent means the
    Wi-Fi defaults from the settings."""

    prefer: str | None = None                   # format tried first in both directions
    chunk_ms: int = L.DEFAULT_CHUNK_MS
    preroll_ms: int = L.DEFAULT_PREROLL_MS
    ahead_ms: int = L.MAX_AHEAD_MS              # cap on the send-ahead derived from play_buf_ms
    ahead_margin_ms: int = L.AHEAD_MARGIN_MS    # ahead_ms <= play_buf_ms - this


BLE_AUDIO_PROFILE = AudioProfile(prefer="adpcm", chunk_ms=L.BLE_CHUNK_MS, preroll_ms=L.BLE_PREROLL_MS,
                                 ahead_ms=L.BLE_AHEAD_MS, ahead_margin_ms=L.BLE_AHEAD_MARGIN_MS)

MAX_RX_BYTES = 64 * 1024   # transport-level cap; the protocol cap is far smaller
__all__ = ["Incoming", "Link", "LinkClosed", "AudioProfile", "BLE_AUDIO_PROFILE", "parse_text", "dump_json",
           "MAX_RX_BYTES", "L"]
