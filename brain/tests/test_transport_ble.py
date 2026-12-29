"""BLE framing (PROTOCOL.md section 10), the committed test vectors, the
bridge link over a fake GATT client, and a session served through it."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Callable

import pytest

import pocket_brain.apps  # noqa: F401
from pocket_brain.clock import settle
from pocket_brain.protocol import audio as A
from pocket_brain.protocol import ble as B
from pocket_brain.protocol import limits as L
from pocket_brain.session import SessionRegistry
from pocket_brain.transport.base import LinkClosed, dump_json
from pocket_brain.transport.ble_bridge import BleBridge, BleLink
from pocket_brain.transport.ble_framing import (
    Reassembler, VECTOR_MTUS, dump_vectors, fits_single, fragment, fragment_count, fragment_payload,
)
from pocket_sim.ble_shim import BleShim
from tests.conftest import FakeLink, hello_dict

VECTORS = Path(__file__).resolve().parents[1] / "pocket_brain" / "protocol" / "vectors" / "ble_framing.json"


# ------------------------------------------------------------------ framing

def test_fragment_header_layout_single_message():
    frags = fragment(B.CHANNEL_CTRL, b'{"t":"ping","ts":1}', 100, counter=9)
    assert len(frags) == 1
    f = frags[0]
    assert f[0] >> 6 == B.POS_SINGLE
    assert (f[0] >> 5) & 1 == B.CHANNEL_CTRL
    assert f[0] & 31 == 9
    assert f[1] == 0
    assert int.from_bytes(f[2:4], "little") == 19
    assert f[4:] == b'{"t":"ping","ts":1}'


def test_fragment_positions_and_counter_wrap():
    msg = bytes(range(256)) * 3                      # 768 bytes
    frags = fragment(B.CHANNEL_AUDIO, msg, 100, counter=30)
    cap = fragment_payload(100)                      # 95
    assert len(frags) == fragment_count(len(msg), 100)
    positions = [f[0] >> 6 for f in frags]
    assert positions[0] == B.POS_FIRST and positions[-1] == B.POS_LAST
    assert all(p == B.POS_MIDDLE for p in positions[1:-1])
    assert all((f[0] >> 5) & 1 == B.CHANNEL_AUDIO for f in frags)
    assert [f[0] & 31 for f in frags] == [(30 + i) % 32 for i in range(len(frags))]
    assert len(frags[0]) == 2 + 2 + cap - 2          # first carries the length
    assert all(len(f) == 2 + cap for f in frags[1:-1])
    assert b"".join([frags[0][4:]] + [f[2:] for f in frags[1:]]) == msg


@pytest.mark.parametrize("mtu", VECTOR_MTUS)
@pytest.mark.parametrize("size", [0, 1, 17, 18, 19, 500, 1604, 2048])
def test_fragment_reassemble_round_trip(mtu: int, size: int):
    msg = bytes((i * 31 + 7) & 0xFF for i in range(size))
    frags = fragment(B.CHANNEL_CTRL, msg, mtu, counter=5)
    assert all(len(f) <= mtu - B.ATT_HEADER_BYTES for f in frags)
    assert (len(frags) == 1) == fits_single(size, mtu)
    r = Reassembler()
    events = [e for f in frags for e in r.feed(f)]
    assert [e.kind for e in events] == ["message"]
    assert events[0].data == msg and events[0].channel == B.CHANNEL_CTRL
    assert r.stats.messages == 1 and r.stats.errors == 0


def test_mtu_too_small_is_rejected():
    with pytest.raises(ValueError):
        fragment(B.CHANNEL_CTRL, b"x", 7)


def test_counter_gap_discards_partial_and_reports_bad_frag():
    msg = bytes(300)
    frags = fragment(B.CHANNEL_CTRL, msg, 100, counter=0)
    assert len(frags) >= 3
    r = Reassembler()
    r.feed(frags[0])
    events = r.feed(frags[2])                      # frags[1] lost
    assert [e.kind for e in events] == ["error"] and events[0].code == "bad_frag"
    assert r.stats.gaps == 1
    # a fresh message afterwards still works, whatever its counter
    again = fragment(B.CHANNEL_CTRL, b"ok", 100, counter=17)
    events = r.feed(again[0])
    assert events and events[0].kind == "message" and events[0].data == b"ok"


def test_middle_without_start_and_second_first_are_errors():
    r = Reassembler()
    msg = bytes(300)
    frags = fragment(B.CHANNEL_CTRL, msg, 100, counter=0)
    events = r.feed(frags[1])
    assert events[0].kind == "error" and events[0].code == "bad_frag"
    r = Reassembler()
    r.feed(frags[0])
    events = r.feed(fragment(B.CHANNEL_CTRL, b"x", 100, counter=1)[0])
    kinds = [(e.kind, e.code) for e in events]
    assert ("error", "bad_frag") in kinds
    assert events[-1].kind == "message" and events[-1].data == b"x"


def test_declared_length_over_buffer_is_too_big():
    r = Reassembler()
    huge = fragment(B.CHANNEL_CTRL, bytes(L.BLE_REASSEMBLY_BYTES + 1), 517, counter=0)
    events = r.feed(huge[0])
    assert events[0].kind == "error" and events[0].code == "too_big"
    for f in huge[1:]:
        assert r.feed(f) == []                       # one report per rejected message, not per fragment
    assert r.stats.errors == 1
    ping = fragment(B.CHANNEL_CTRL, b'{"t":"ping"}', 517, counter=len(huge))
    assert [e.kind for e in r.feed(ping[0])] == ["message"]
    audio = Reassembler()
    too_long = fragment(B.CHANNEL_AUDIO, bytes(L.MAX_AUDIO_BYTES + 1), 517, counter=0)
    assert audio.feed(too_long[0])[0].code == "too_big"


def test_short_and_mismatched_fragments_are_errors():
    r = Reassembler()
    assert r.feed(b"\xc0")[0].code == "bad_frag"                      # one byte
    assert r.feed(bytes([B.POS_FIRST << 6, 0]))[0].code == "bad_frag"  # no length
    bad = bytes([B.POS_SINGLE << 6 | 3, 0]) + (5).to_bytes(2, "little") + b"abc"
    assert r.feed(bad)[0].code == "bad_frag"                          # length mismatch


def test_committed_vectors_match_the_code():
    assert VECTORS.is_file(), "run tools/gen_ble_vectors.py"
    assert VECTORS.read_text(encoding="utf-8") == dump_vectors(), "vectors drifted: run tools/gen_ble_vectors.py"
    data = json.loads(VECTORS.read_text(encoding="utf-8"))
    assert len(data["vectors"]) == 7 * len(VECTOR_MTUS)
    for vec in data["vectors"]:
        msg = bytes.fromhex(vec["message_hex"])
        frags = [bytes.fromhex(h) for h in vec["fragments_hex"]]
        assert frags == fragment(vec["channel"], msg, vec["mtu"], vec["counter"])
        r = Reassembler()
        events = [e for f in frags for e in r.feed(f)]
        assert len(events) == 1 and events[0].kind == "message" and events[0].data == msg
    adpcm = next(v for v in data["vectors"] if v["name"] == "audio_adpcm_168" and v["mtu"] == 517)
    assert len(adpcm["fragments_hex"]) == 1, "a 20 ms ADPCM frame must fit one fragment at MTU 517"


# ------------------------------------------------------------- fake client

class FakeGattClient:
    """Stands in for bleak.BleakClient: records writes, lets a test inject
    notifications, and can simulate a disconnect."""

    def __init__(self, mtu: int = 247, disconnected_callback: Callable[..., None] | None = None) -> None:
        self.mtu_size = mtu
        self.is_connected = True
        self.disconnected_callback = disconnected_callback   # constructor only, like bleak >= 1.0
        self.notify: dict[str, Callable[[Any, bytearray], None]] = {}
        self.writes: list[tuple[str, bytes, bool]] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.info = {"proto": 1, "fw": "fake", "caps": {"mic": ["adpcm"]}}

    def drop(self) -> None:
        """The radio lost the device: what bleak does on an unsolicited disconnect."""
        self.is_connected = False
        if self.disconnected_callback is not None:
            self.disconnected_callback(self)

    async def start_notify(self, char: str, callback: Callable[[Any, bytearray], None]) -> None:
        self.notify[char] = callback

    async def stop_notify(self, char: str) -> None:
        self.notify.pop(char, None)

    async def write_gatt_char(self, char: str, data: bytes, response: bool = False) -> None:
        if not self.is_connected:
            raise OSError("not connected")
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        await asyncio.sleep(0)
        self.writes.append((char, bytes(data), response))
        self.in_flight -= 1

    async def read_gatt_char(self, char: str) -> bytearray:
        assert char == B.INFO_UUID
        return bytearray(json.dumps(self.info).encode("utf-8"))

    async def disconnect(self) -> None:
        self.is_connected = False

    # test helpers
    def push(self, char: str, frag: bytes) -> None:
        self.notify[char](None, bytearray(frag))

    def push_message(self, char: str, channel: int, data: bytes, counter: int = 0) -> int:
        frags = fragment(channel, data, self.mtu_size, counter)
        for f in frags:
            self.push(char, f)
        return (counter + len(frags)) % B.COUNTER_MOD

    def written(self, char: str) -> list[bytes]:
        return [d for c, d, _ in self.writes if c == char]


@pytest.mark.asyncio
async def test_link_send_json_and_audio_fragment_in_order_one_write_at_a_time():
    client = FakeGattClient(mtu=100)
    link = BleLink(client, "AA:BB")
    await link.start()
    assert set(client.notify) == {B.CTRL_TX_UUID, B.AUDIO_TX_UUID}
    big = {"t": "text.body", "sid": 1, "body": "y" * 400}
    frame = A.pack_audio(A.FMT_ADPCM, 130, 1, bytes(164))
    await asyncio.gather(link.send_json({"t": "ping", "ts": 1}), link.send_json(big), link.send_audio(frame))
    ctrl = client.written(B.CTRL_RX_UUID)
    assert all(not resp for _, _, resp in client.writes)
    assert client.max_in_flight == 1
    r = Reassembler()
    messages = [e.data for f in ctrl for e in r.feed(f) if e.kind == "message"]
    assert messages == [dump_json({"t": "ping", "ts": 1}).encode(), dump_json(big).encode()]
    assert r.stats.errors == 0                       # counters continued across messages
    audio = client.written(B.AUDIO_RX_UUID)
    assert len(audio) == fragment_count(len(frame), 100)   # two fragments at this small MTU
    ra = Reassembler()
    assert [e.data for f in audio for e in ra.feed(f) if e.kind == "message"] == [frame]
    assert link.stats.tx_messages == 3


@pytest.mark.asyncio
async def test_link_receives_control_and_audio_and_reports_bad_frag():
    client = FakeGattClient(mtu=100)
    link = BleLink(client, "AA:BB")
    await link.start()
    hello = hello_dict("ble-1")
    counter = client.push_message(B.CTRL_TX_UUID, B.CHANNEL_CTRL, dump_json(hello).encode(), 0)
    frame = A.pack_audio(A.FMT_ADPCM, 5, 0, bytes(164))
    client.push_message(B.AUDIO_TX_UUID, B.CHANNEL_AUDIO, frame, 0)
    first = await link.__anext__()
    second = await link.__anext__()
    assert first.json == hello and second.audio == frame
    # a lost fragment on the control characteristic
    frags = fragment(B.CHANNEL_CTRL, dump_json({"t": "ping", "ts": 1, "pad": "z" * 300}).encode(), 100, counter)
    client.push(B.CTRL_TX_UUID, frags[0])
    client.push(B.CTRL_TX_UUID, frags[2])
    await settle(6)
    errors = [Reassembler().feed(f)[0] for f in client.written(B.CTRL_RX_UUID)]
    assert errors and json.loads(errors[-1].data)["code"] == "bad_frag"
    assert link.stats.rx_errors == 1
    client.push_message(B.CTRL_TX_UUID, B.CHANNEL_CTRL, dump_json({"t": "ping", "ts": 2}).encode(), 20)
    assert (await link.__anext__()).json == {"t": "ping", "ts": 2}


@pytest.mark.asyncio
async def test_link_ends_on_disconnect_and_refuses_sends():
    client = FakeGattClient()
    link = BleLink(client, "AA:BB")
    await link.start()
    link.on_disconnected(client)
    with pytest.raises(StopAsyncIteration):
        await link.__anext__()
    with pytest.raises(LinkClosed):
        await link.send_json({"t": "ping", "ts": 1})
    await link.close()
    assert not client.is_connected


@pytest.mark.asyncio
async def test_oversized_json_is_refused_before_framing():
    link = BleLink(FakeGattClient(), "AA:BB")
    with pytest.raises(ValueError):
        await link.send_json({"t": "ping", "ts": 1, "pad": "x" * L.MAX_JSON_BYTES})


@pytest.mark.asyncio
async def test_bridge_serves_a_session_over_the_fake_client(registry: SessionRegistry):
    """The real registry answers a BLE device's hello with welcome, status
    and a launcher screen, all fragmented for the client's MTU; a second
    connection with the token resumes."""
    clients: list[FakeGattClient] = []

    async def connect(on_disconnected: Callable[..., None]) -> tuple[FakeGattClient, str]:
        client = FakeGattClient(mtu=247, disconnected_callback=on_disconnected)
        clients.append(client)
        return client, f"AA:BB:{len(clients)}"

    bridge = BleBridge(registry, connect, backoff_s=(0.01,))
    task = asyncio.create_task(bridge.run())
    for _ in range(50):
        if clients and B.CTRL_TX_UUID in clients[0].notify:
            break
        await settle(2)
    client = clients[0]
    caps = {"mic": ["pcm16", "adpcm"], "spk": ["pcm16", "adpcm"]}     # as the firmware advertises
    client.push_message(B.CTRL_TX_UUID, B.CHANNEL_CTRL, dump_json(hello_dict("ble-dev", caps=caps)).encode(), 0)
    await settle(40)   # the link's writer task adds a few loop turns per message
    r = Reassembler()
    received = [json.loads(e.data) for f in client.written(B.CTRL_RX_UUID) for e in r.feed(f) if e.kind == "message"]
    types = [m["t"] for m in received]
    assert types[:3] == ["welcome", "status.set", "screen.show"], types
    welcome = received[0]
    # Section 10: adpcm both ways even though pcm16 is offered, 20 ms chunks,
    # 600 ms preroll and ahead near play_buf_ms - 1000 (the hello carries no
    # play_buf_ms, so the protocol's 2000 ms fallback applies).
    assert welcome["audio"] == {"mic": "adpcm", "spk": "adpcm", "rate": 16000, "chunk_ms": L.BLE_CHUNK_MS,
                                "preroll_ms": L.BLE_PREROLL_MS,
                                "ahead_ms": L.ahead_ms_for(L.DEFAULT_PLAY_BUF_MS, margin=L.BLE_AHEAD_MARGIN_MS)}
    assert received[2]["type"] == "list"
    assert all(len(f) <= 247 - B.ATT_HEADER_BYTES for f in client.written(B.CTRL_RX_UUID))
    assert r.stats.errors == 0
    # the device drops without a single send having happened: bleak's
    # disconnected_callback (constructor argument) must end the link, and
    # the bridge reconnects and the session resumes
    client.drop()
    for _ in range(100):
        if len(clients) > 1 and B.CTRL_TX_UUID in clients[1].notify:
            break
        await settle(2)
    assert len(clients) == 2
    clients[1].push_message(B.CTRL_TX_UUID, B.CHANNEL_CTRL,
                            dump_json(hello_dict("ble-dev", session=welcome["session"], caps=caps)).encode(), 0)
    await settle(40)   # the link's writer task adds a few loop turns per message
    r2 = Reassembler()
    again = [json.loads(e.data) for f in clients[1].written(B.CTRL_RX_UUID) for e in r2.feed(f) if e.kind == "message"]
    assert again[0]["t"] == "welcome" and again[0]["resumed"] is True
    assert bridge.sessions_served == 2
    bridge.stop()
    clients[1].drop()
    await asyncio.wait_for(task, 5)


@pytest.mark.asyncio
async def test_bridge_handles_a_drop_during_connect(registry: SessionRegistry):
    """bleak may report the disconnect before start_notify finished; the
    bridge must not serve a dead client forever."""
    attempts = 0

    async def connect(on_disconnected: Callable[..., None]) -> tuple[FakeGattClient, str]:
        nonlocal attempts
        attempts += 1
        client = FakeGattClient(mtu=247, disconnected_callback=on_disconnected)
        if attempts == 1:
            client.drop()                              # gone before the link exists
        return client, "AA:BB"

    bridge = BleBridge(registry, connect, backoff_s=(0.01,))
    task = asyncio.create_task(bridge.run())
    for _ in range(200):
        if attempts >= 2:
            break
        await asyncio.sleep(0.005)
    assert attempts >= 2
    bridge.stop()
    if bridge.link is not None:
        bridge.link.on_disconnected()
    await asyncio.wait_for(task, 5)


@pytest.mark.asyncio
async def test_shim_uses_real_framing_and_round_trips():
    inner = FakeLink()
    shim = BleShim(inner, mtu=100, rate_kbps=10_000, latency_ms=0)
    await shim.send_json({"t": "text.body", "sid": 1, "body": "b" * 300})
    assert shim.stats.max_fragments == fragment_count(len(dump_json({"t": "text.body", "sid": 1, "body": "b" * 300})), 100)
    await delivered(lambda: inner.sent_json())
    assert inner.sent_json()[0]["body"] == "b" * 300
    with pytest.raises(LinkClosed):
        await shim.send_json({"t": "text.body", "sid": 1, "body": "b" * 2100})
    assert shim.stats.refused == 1


async def delivered(predicate: Callable[[], Any], timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        assert loop.time() < deadline, "not delivered in time"
        await asyncio.sleep(0.005)


@pytest.mark.asyncio
async def test_shim_pipelines_latency_and_keeps_order_outgoing():
    """Ten messages sent back to back through 100 ms of latency arrive
    after about 100 ms, not after a second, and in order despite jitter."""
    inner = FakeLink()
    shim = BleShim(inner, mtu=200, rate_kbps=10_000, latency_ms=100, jitter_ms=60, seed=3)
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    for n in range(10):
        await shim.send_json({"t": "ping", "ts": n})
    sent_in = loop.time() - t0
    assert sent_in < 0.05, f"the sender waited for the propagation: {sent_in:.3f} s"
    await delivered(lambda: len(inner.sent_json()) == 10)
    took = loop.time() - t0
    assert 0.09 <= took < 0.5, took
    assert [m["ts"] for m in inner.sent_json()] == list(range(10))
    await shim.close()


@pytest.mark.asyncio
async def test_shim_pipelines_latency_and_keeps_order_incoming():
    inner = FakeLink()
    shim = BleShim(inner, mtu=200, rate_kbps=10_000, latency_ms=100, jitter_ms=60, seed=5)
    for n in range(10):
        inner.feed_json({"t": "ping", "ts": n})
    inner.disconnect()
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    got = [incoming.json["ts"] async for incoming in shim]
    took = loop.time() - t0
    assert got == list(range(10))
    assert 0.09 <= took < 0.5, took


@pytest.mark.asyncio
async def test_shim_rate_limit_paces_the_sender():
    """At 8 kbit/s a kilobyte takes about a second; the sender is held for
    its slot, so it cannot run ahead of the radio."""
    inner = FakeLink()
    shim = BleShim(inner, mtu=517, rate_kbps=80, latency_ms=0)
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    for _ in range(5):
        await shim.send_audio(bytes(400))              # 5 x (400 + headers) bytes ~ 16.6 kbit
    took = loop.time() - t0
    assert 0.15 <= took < 0.6, took
    await delivered(lambda: len(inner.sent_audio()) == 5)
    await shim.close()


@pytest.mark.asyncio
async def test_shim_close_flushes_what_the_radio_took():
    inner = FakeLink()
    shim = BleShim(inner, mtu=517, rate_kbps=10_000, latency_ms=50)
    await shim.send_json({"t": "bye", "reason": "test"})
    await shim.close()
    assert inner.sent_json()[-1]["t"] == "bye"
    assert inner.closed


@pytest.mark.asyncio
async def test_shim_reports_a_closed_inner_link_on_the_next_send():
    inner = FakeLink()
    shim = BleShim(inner, mtu=517, rate_kbps=10_000, latency_ms=0)
    await shim.send_json({"t": "ping", "ts": 1})
    await delivered(lambda: inner.sent_json())
    inner.closed = True
    await shim.send_json({"t": "ping", "ts": 2})       # the radio takes it; the stack fails later
    await asyncio.sleep(0.02)
    with pytest.raises(LinkClosed):
        await shim.send_json({"t": "ping", "ts": 3})
    await shim.close()
