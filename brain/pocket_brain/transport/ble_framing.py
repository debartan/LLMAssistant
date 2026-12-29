"""Fragmentation and reassembly of protocol messages over BLE GATT
(docs/PROTOCOL.md section 10).

Every ATT payload starts with a 2-byte header: byte 0 is
``position(2 bits) | channel(1 bit) | counter(5 bits)``, byte 1 is reserved
and zero. A first or single fragment carries the total message length as a
uint16 little-endian before the payload. The counter increments by one per
fragment on a channel, modulo 32, so a lost fragment is detected as a gap.

The same code produces the test vectors in
``pocket_brain/protocol/vectors/ble_framing.json`` that the firmware and
the Android brain check themselves against.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from ..protocol import audio as A
from ..protocol import ble as B
from ..protocol import limits as L


def fragment_payload(mtu: int) -> int:
    """Payload bytes available in a middle or last fragment at this MTU."""
    cap = mtu - B.ATT_HEADER_BYTES - B.FRAG_HEADER_BYTES
    if cap - B.LENGTH_BYTES < 1:
        raise ValueError(f"MTU {mtu} too small for the fragment header")
    return cap


def fits_single(size: int, mtu: int) -> bool:
    return size <= fragment_payload(mtu) - B.LENGTH_BYTES


def fragment(channel: int, message: bytes, mtu: int, counter: int = 0) -> list[bytes]:
    """Split ``message`` into ATT payloads for ``channel``; the first fragment
    gets ``counter``, each following one the next value modulo 32."""
    if channel not in (B.CHANNEL_CTRL, B.CHANNEL_AUDIO):
        raise ValueError(f"bad channel {channel}")
    size = len(message)
    if size > 0xFFFF:
        raise ValueError(f"message of {size} bytes cannot be framed")
    cap = fragment_payload(mtu)
    first_cap = cap - B.LENGTH_BYTES
    length = size.to_bytes(2, "little")

    def header(position: int, count: int) -> bytes:
        return bytes([(position << 6) | (channel << 5) | (count % B.COUNTER_MOD), 0])

    if size <= first_cap:
        return [header(B.POS_SINGLE, counter) + length + message]
    frags = [header(B.POS_FIRST, counter) + length + message[:first_cap]]
    pos = first_cap
    counter += 1
    while True:
        remaining = size - pos
        if remaining <= cap:
            frags.append(header(B.POS_LAST, counter) + message[pos:])
            return frags
        frags.append(header(B.POS_MIDDLE, counter) + message[pos:pos + cap])
        pos += cap
        counter += 1


def fragment_count(size: int, mtu: int) -> int:
    """How many fragments a message of ``size`` bytes takes (no bytes built)."""
    cap = fragment_payload(mtu)
    first_cap = cap - B.LENGTH_BYTES
    if size <= first_cap:
        return 1
    rest = size - first_cap
    return 1 + (rest + cap - 1) // cap


@dataclass
class Event:
    """Output of ``Reassembler.feed``: a whole message or an error."""

    kind: str                       # "message" or "error"
    channel: int = B.CHANNEL_CTRL
    data: bytes = b""
    code: str = ""                  # "bad_frag" or "too_big" for errors
    msg: str = ""


@dataclass
class ReassemblerStats:
    messages: int = 0
    fragments: int = 0
    errors: int = 0
    gaps: int = 0


class Reassembler:
    """Rebuilds messages from fragments arriving in order on one GATT
    characteristic. A counter gap discards the partial message and reports
    ``bad_frag``; a declared length above the channel's buffer reports
    ``too_big``. A rejected message is reported once: the rest of its
    fragments are dropped silently until its last one or the next start."""

    def __init__(self, *, max_ctrl: int = L.BLE_REASSEMBLY_BYTES, max_audio: int = L.MAX_AUDIO_BYTES) -> None:
        self.limits = {B.CHANNEL_CTRL: max_ctrl, B.CHANNEL_AUDIO: max_audio}
        self.expected: int | None = None
        self._buf: bytearray | None = None
        self._channel = B.CHANNEL_CTRL
        self._total = 0
        self._skipping = False          # the rest of a rejected message is still arriving
        self.stats = ReassemblerStats()

    def reset(self) -> None:
        self.expected = None
        self._buf = None
        self._skipping = False

    def _error(self, events: list[Event], code: str, msg: str, channel: int = B.CHANNEL_CTRL,
               position: int | None = None) -> None:
        self.stats.errors += 1
        self._buf = None
        if position is not None:        # a FIRST or MIDDLE has more fragments of this message behind it
            self._skipping = position in (B.POS_FIRST, B.POS_MIDDLE)
        events.append(Event("error", channel, code=code, msg=msg))

    def feed(self, frag: bytes) -> list[Event]:
        events: list[Event] = []
        self.stats.fragments += 1
        if len(frag) < B.FRAG_HEADER_BYTES:
            self._error(events, "bad_frag", f"{len(frag)}-byte fragment")
            self.expected = None
            return events
        position = frag[0] >> 6
        channel = (frag[0] >> 5) & 1
        counter = frag[0] & (B.COUNTER_MOD - 1)
        gap = self.expected is not None and counter != self.expected
        self.expected = (counter + 1) % B.COUNTER_MOD
        if gap:
            self.stats.gaps += 1
            had_partial = self._buf is not None
            self._buf = None
            if position in (B.POS_MIDDLE, B.POS_LAST):
                if had_partial or not self._skipping:
                    self._error(events, "bad_frag", f"counter gap before {counter}", channel, position)
                self._skipping = position == B.POS_MIDDLE
                return events
            if had_partial:
                self._error(events, "bad_frag", f"counter gap before {counter}", channel, position)
        if position in (B.POS_FIRST, B.POS_SINGLE):
            if self._buf is not None:
                self._error(events, "bad_frag", "new message while reassembling", self._channel)
            self._skipping = False                      # a start always ends a skip
            if len(frag) < B.FRAG_HEADER_BYTES + B.LENGTH_BYTES:
                self._error(events, "bad_frag", "first fragment without a length", channel, position)
                return events
            total = int.from_bytes(frag[2:4], "little")
            payload = frag[4:]
            if total > self.limits[channel]:
                self._error(events, "too_big", f"{total} > {self.limits[channel]}", channel, position)
                return events
            if position == B.POS_SINGLE:
                if len(payload) != total:
                    self._error(events, "bad_frag", f"single fragment carries {len(payload)} of {total}", channel)
                    return events
                self.stats.messages += 1
                events.append(Event("message", channel, bytes(payload)))
                return events
            if len(payload) >= total:
                self._error(events, "bad_frag", "first fragment holds the whole message", channel, position)
                return events
            self._buf = bytearray(payload)
            self._channel = channel
            self._total = total
            return events
        # middle or last
        if self._buf is None:
            if not self._skipping:
                self._error(events, "bad_frag", "fragment without a start", channel)
            self._skipping = position == B.POS_MIDDLE
            return events
        if channel != self._channel:
            self._error(events, "bad_frag", "channel changed mid-message", channel, position)
            return events
        payload = frag[2:]
        if len(self._buf) + len(payload) > self._total:
            self._error(events, "bad_frag", "more bytes than the declared length", channel, position)
            return events
        self._buf += payload
        if position == B.POS_LAST:
            if len(self._buf) != self._total:
                self._error(events, "bad_frag", f"last fragment at {len(self._buf)} of {self._total}", channel)
                return events
            data = bytes(self._buf)
            self._buf = None
            self.stats.messages += 1
            events.append(Event("message", channel, data))
        return events


# ------------------------------------------------------------ test vectors

VECTOR_MTUS = (23, 100, 247, 517)


def _vector_messages() -> list[tuple[str, int, int, bytes]]:
    """(name, channel, start counter, message) in a fixed order."""
    ping = b'{"t":"ping","ts":1}'
    items = [{"id": f"note-{i:02d}", "label": f"Standup notes {i}", "value": f"12-{i + 1:02d}"} for i in range(12)]
    show = json.dumps({"t": "screen.show", "sid": 4, "type": "list", "title": "Notes", "sel": 0, "items": items},
                      separators=(",", ":")).encode("utf-8")
    words = ("the quick brown fox jumps over the lazy dog " * 60).encode("utf-8")
    body = words[: 1500 - len(b'{"t":"text.body","sid":5,"body":""}')]
    text = json.dumps({"t": "text.body", "sid": 5, "body": body.decode("utf-8")}, separators=(",", ":")).encode("utf-8")
    adpcm = A.pack_audio(A.FMT_ADPCM, 130, 7, bytes((i * 7) & 0xFF for i in range(164)))
    pcm = A.pack_audio(A.FMT_PCM16, 131, 65535, bytes((i * 13) & 0xFF for i in range(1280)))
    return [
        ("ping_single", B.CHANNEL_CTRL, 0, ping),
        ("ping_counter_wrap", B.CHANNEL_CTRL, 31, ping),
        ("list_show_600", B.CHANNEL_CTRL, 5, show),
        ("text_body_1500", B.CHANNEL_CTRL, 0, text),
        ("empty_message", B.CHANNEL_CTRL, 3, b""),
        ("audio_adpcm_168", B.CHANNEL_AUDIO, 0, adpcm),
        ("audio_pcm16_1284", B.CHANNEL_AUDIO, 30, pcm),
    ]


def make_vectors() -> dict[str, Any]:
    vectors = []
    for name, channel, counter, message in _vector_messages():
        for mtu in VECTOR_MTUS:
            frags = fragment(channel, message, mtu, counter)
            vectors.append({
                "name": name, "mtu": mtu, "channel": channel, "counter": counter,
                "message_hex": message.hex(), "fragments_hex": [f.hex() for f in frags],
            })
    return {
        "spec": "docs/PROTOCOL.md section 10",
        "header": "byte0 = position(2 bits: 01 first, 00 middle, 10 last, 11 single) | channel(1 bit) | counter(5 bits);"
                  " byte1 = 0; first/single fragments then carry uint16 LE total length; payload per fragment ="
                  " mtu - 3 (ATT) - 2 (header) [- 2 (length) in first/single]",
        "limits": {"ctrl": L.BLE_REASSEMBLY_BYTES, "audio": L.MAX_AUDIO_BYTES},
        "vectors": vectors,
    }


def dump_vectors() -> str:
    return json.dumps(make_vectors(), indent=1) + "\n"


__all__ = ["fragment", "fragment_count", "fragment_payload", "fits_single", "Reassembler", "Event",
           "ReassemblerStats", "make_vectors", "dump_vectors", "VECTOR_MTUS"]
