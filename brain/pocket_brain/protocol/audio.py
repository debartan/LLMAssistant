"""Audio message framing (docs/PROTOCOL.md section 6) and IMA ADPCM.

A binary audio message is a 4-byte header followed by samples::

    byte 0   fmt     0x01 pcm16, 0x02 adpcm, 0x03 opus (reserved)
    byte 1   stream  stream id
    byte 2-3 seq     uint16 little-endian, per stream, wraps
    byte 4.. payload

An ADPCM payload is one block: a 4-byte block header (int16 predictor,
uint8 step index, one zero byte) followed by packed 4-bit samples, low
nibble first.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

from . import limits as L
from .messages import ProtocolError

FMT_PCM16 = 0x01
FMT_ADPCM = 0x02
FMT_OPUS = 0x03

FORMAT_CODES: dict[str, int] = {"pcm16": FMT_PCM16, "adpcm": FMT_ADPCM, "opus": FMT_OPUS}
FORMAT_NAMES: dict[int, str] = {v: k for k, v in FORMAT_CODES.items()}

_HEADER = struct.Struct("<BBH")
ADPCM_BLOCK_HEADER = struct.Struct("<hBB")
ADPCM_HEADER_BYTES = ADPCM_BLOCK_HEADER.size


@dataclass(frozen=True)
class AudioHeader:
    fmt: int
    stream: int
    seq: int

    @property
    def fmt_name(self) -> str:
        return FORMAT_NAMES.get(self.fmt, f"0x{self.fmt:02x}")


def pack_audio(fmt: int, stream: int, seq: int, payload: bytes) -> bytes:
    if fmt not in FORMAT_NAMES:
        raise ProtocolError("bad_audio", f"unknown format {fmt}")
    if not 0 <= stream <= 255:
        raise ProtocolError("bad_audio", f"stream {stream} out of range")
    data = _HEADER.pack(fmt, stream, seq & 0xFFFF) + payload
    if len(data) > L.MAX_AUDIO_BYTES:
        raise ProtocolError("too_big", f"audio message {len(data)} > {L.MAX_AUDIO_BYTES}")
    return data


def unpack_audio(data: bytes) -> tuple[AudioHeader, bytes]:
    if len(data) < L.AUDIO_HEADER_BYTES:
        raise ProtocolError("bad_audio", "audio message shorter than its header")
    if len(data) > L.MAX_AUDIO_BYTES:
        raise ProtocolError("too_big", f"audio message {len(data)} > {L.MAX_AUDIO_BYTES}")
    fmt, stream, seq = _HEADER.unpack_from(data)
    if fmt not in FORMAT_NAMES:
        raise ProtocolError("bad_audio", f"unknown format {fmt}")
    return AudioHeader(fmt, stream, seq), data[L.AUDIO_HEADER_BYTES:]


class SeqCounter:
    """Per-stream sequence numbers that wrap at 16 bits."""

    def __init__(self) -> None:
        self._next: dict[int, int] = {}

    def take(self, stream: int) -> int:
        seq = self._next.get(stream, 0)
        self._next[stream] = (seq + 1) & 0xFFFF
        return seq

    def reset(self, stream: int) -> None:
        self._next.pop(stream, None)


def payload_duration_ms(fmt: int, payload: bytes, rate: int = L.SAMPLE_RATE) -> float:
    """How much audio a payload holds, in milliseconds."""
    if fmt == FMT_PCM16:
        return len(payload) / L.BYTES_PER_SAMPLE * 1000.0 / rate
    if fmt == FMT_ADPCM:
        samples = max(0, len(payload) - ADPCM_HEADER_BYTES) * 2
        return samples * 1000.0 / rate
    raise ProtocolError("bad_audio", f"cannot size format {fmt}")


def pcm_duration_ms(pcm: bytes, rate: int = L.SAMPLE_RATE) -> float:
    return len(pcm) / L.BYTES_PER_SAMPLE * 1000.0 / rate


# ------------------------------------------------------------ IMA ADPCM

_INDEX_TABLE = (-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8)
_STEP_TABLE = (
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45,
    50, 55, 60, 66, 73, 80, 88, 97, 107, 118, 130, 143, 157, 173, 190, 209, 230,
    253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796, 876, 963,
    1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327,
    3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442,
    11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794,
    32767,
)


def _clamp16(v: int) -> int:
    return -32768 if v < -32768 else 32767 if v > 32767 else v


def _encode_sample(sample: int, state: list[int]) -> int:
    """Encode one sample; ``state`` is [predictor, index], updated in place."""
    predictor, index = state
    step = _STEP_TABLE[index]
    diff = sample - predictor
    code = 0
    if diff < 0:
        code = 8
        diff = -diff
    delta = 0
    if diff >= step:
        code |= 4
        diff -= step
        delta += step
    half = step >> 1
    if diff >= half:
        code |= 2
        diff -= half
        delta += half
    quarter = step >> 2
    if diff >= quarter:
        code |= 1
        delta += quarter
    delta += step >> 3
    predictor = _clamp16(predictor - delta if code & 8 else predictor + delta)
    index += _INDEX_TABLE[code]
    index = 0 if index < 0 else 88 if index > 88 else index
    state[0], state[1] = predictor, index
    return code


def _decode_sample(code: int, state: list[int]) -> int:
    predictor, index = state
    step = _STEP_TABLE[index]
    delta = step >> 3
    if code & 4:
        delta += step
    if code & 2:
        delta += step >> 1
    if code & 1:
        delta += step >> 2
    predictor = _clamp16(predictor - delta if code & 8 else predictor + delta)
    index += _INDEX_TABLE[code]
    index = 0 if index < 0 else 88 if index > 88 else index
    state[0], state[1] = predictor, index
    return predictor


class AdpcmEncoder:
    """Stateful IMA ADPCM encoder. Each ``encode_block`` emits a block that
    carries the encoder state at its start, so blocks decode independently
    while consecutive blocks stay continuous."""

    def __init__(self) -> None:
        self._state = [0, 0]

    def reset(self) -> None:
        self._state = [0, 0]

    def encode_block(self, pcm: bytes) -> bytes:
        if len(pcm) % 2:
            raise ProtocolError("bad_audio", "odd number of PCM bytes")
        n = len(pcm) // 2
        samples = struct.unpack_from(f"<{n}h", pcm)
        header = ADPCM_BLOCK_HEADER.pack(self._state[0], self._state[1], 0)
        out = bytearray(header)
        state = self._state
        low = -1
        for s in samples:
            code = _encode_sample(s, state)
            if low < 0:
                low = code
            else:
                out.append(low | (code << 4))
                low = -1
        if low >= 0:
            out.append(low)
        return bytes(out)


def adpcm_decode_block(block: bytes) -> bytes:
    """Decode one block (header + nibbles) to PCM16 bytes."""
    if len(block) < ADPCM_HEADER_BYTES:
        raise ProtocolError("bad_audio", "ADPCM block shorter than its header")
    predictor, index, _ = ADPCM_BLOCK_HEADER.unpack_from(block)
    if index > 88:
        raise ProtocolError("bad_audio", "ADPCM step index out of range")
    state = [predictor, index]
    nibbles = block[ADPCM_HEADER_BYTES:]
    out = [0] * (len(nibbles) * 2)
    i = 0
    for b in nibbles:
        out[i] = _decode_sample(b & 0x0F, state)
        out[i + 1] = _decode_sample(b >> 4, state)
        i += 2
    return struct.pack(f"<{len(out)}h", *out)


class AdpcmDecoder:
    """Stateless per block; kept as a class for symmetry with the encoder."""

    def decode_block(self, block: bytes) -> bytes:
        return adpcm_decode_block(block)


def encode_for(fmt: int, pcm: bytes, encoder: AdpcmEncoder | None = None) -> bytes:
    """Turn 16 kHz PCM16 into the payload of the given format."""
    if fmt == FMT_PCM16:
        return pcm
    if fmt == FMT_ADPCM:
        return (encoder or AdpcmEncoder()).encode_block(pcm)
    raise ProtocolError("bad_audio", f"cannot encode format {fmt}")


def decode_from(fmt: int, payload: bytes) -> bytes:
    """Turn a payload of the given format into PCM16 bytes."""
    if fmt == FMT_PCM16:
        return payload
    if fmt == FMT_ADPCM:
        return adpcm_decode_block(payload)
    raise ProtocolError("bad_audio", f"cannot decode format {fmt}")
