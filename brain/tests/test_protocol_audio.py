import math
import struct

import numpy as np
import pytest

from pocket_brain.protocol import audio as A
from pocket_brain.protocol import limits as L
from pocket_brain.protocol.messages import ProtocolError


def sine_pcm(seconds: float = 0.5, freq: float = 440.0, amp: int = 12000) -> bytes:
    n = int(L.SAMPLE_RATE * seconds)
    t = np.arange(n) / L.SAMPLE_RATE
    samples = (amp * np.sin(2 * math.pi * freq * t)).astype("<i2")
    return samples.tobytes()


def test_header_round_trip():
    payload = b"\x01\x02" * 320
    data = A.pack_audio(A.FMT_PCM16, 130, 7, payload)
    assert len(data) == 4 + 640
    header, back = A.unpack_audio(data)
    assert header == A.AudioHeader(A.FMT_PCM16, 130, 7)
    assert back == payload
    assert header.fmt_name == "pcm16"


def test_seq_wraps_at_16_bits():
    seq = A.SeqCounter()
    for _ in range(65535):
        seq.take(5)
    assert seq.take(5) == 65535
    assert seq.take(5) == 0
    data = A.pack_audio(A.FMT_PCM16, 5, 70000, b"")
    assert A.unpack_audio(data)[0].seq == 70000 & 0xFFFF


def test_size_and_format_checks():
    with pytest.raises(ProtocolError) as exc:
        A.pack_audio(A.FMT_PCM16, 1, 0, b"\0" * 1601)
    assert exc.value.code == "too_big"
    with pytest.raises(ProtocolError) as exc:
        A.unpack_audio(b"\x09\x01\x00\x00")
    assert exc.value.code == "bad_audio"
    with pytest.raises(ProtocolError):
        A.unpack_audio(b"\x01\x01")


def test_durations():
    pcm = b"\0" * 1280
    assert A.payload_duration_ms(A.FMT_PCM16, pcm) == 40.0
    block = A.AdpcmEncoder().encode_block(b"\0" * 640)
    assert len(block) == A.ADPCM_HEADER_BYTES + 160
    assert A.payload_duration_ms(A.FMT_ADPCM, block) == 20.0


def test_adpcm_round_trip_snr():
    pcm = sine_pcm(0.5)
    enc = A.AdpcmEncoder()
    frame = L.MIC_FRAME_SAMPLES * 2
    decoded = bytearray()
    for i in range(0, len(pcm), frame):
        block = enc.encode_block(pcm[i:i + frame])
        decoded += A.adpcm_decode_block(block)
    x = np.frombuffer(pcm, dtype="<i2").astype(np.float64)
    y = np.frombuffer(bytes(decoded), dtype="<i2").astype(np.float64)
    assert len(x) == len(y)
    noise = x - y
    snr_db = 10 * math.log10(np.sum(x * x) / max(1.0, np.sum(noise * noise)))
    assert snr_db > 20, snr_db


def test_adpcm_blocks_decode_independently():
    pcm = sine_pcm(0.1)
    enc = A.AdpcmEncoder()
    blocks = [enc.encode_block(pcm[i:i + 640]) for i in range(0, len(pcm), 640)]
    second_alone = A.adpcm_decode_block(blocks[1])
    predictor, index, zero = A.ADPCM_BLOCK_HEADER.unpack_from(blocks[1])
    assert zero == 0 and 0 <= index <= 88
    assert len(second_alone) == 640
    # the header carries the state, so decoding block 1 alone equals decoding it in sequence
    decoded_seq = b"".join(A.adpcm_decode_block(b) for b in blocks)
    assert decoded_seq[640:1280] == second_alone


def test_adpcm_rejects_bad_blocks():
    with pytest.raises(ProtocolError):
        A.adpcm_decode_block(b"\0\0")
    bad = struct.pack("<hBB", 0, 99, 0) + b"\0" * 10
    with pytest.raises(ProtocolError):
        A.adpcm_decode_block(bad)
    with pytest.raises(ProtocolError):
        A.AdpcmEncoder().encode_block(b"\0" * 3)


def test_encode_decode_helpers():
    pcm = sine_pcm(0.02)
    assert A.encode_for(A.FMT_PCM16, pcm) == pcm
    assert A.decode_from(A.FMT_PCM16, pcm) == pcm
    block = A.encode_for(A.FMT_ADPCM, pcm)
    assert len(A.decode_from(A.FMT_ADPCM, block)) == len(pcm)
    with pytest.raises(ProtocolError):
        A.encode_for(A.FMT_OPUS, pcm)
