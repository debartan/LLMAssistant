"""A ``Link`` over a BLE GATT connection, and a bridge that serves such a
device with the ordinary ``SessionRegistry``.

The GATT client is abstracted as ``GattClient`` (the subset of
``bleak.BleakClient`` we use) so the bridge is testable without a radio.
``tools/ble_bridge.py`` wires in bleak.
"""

from __future__ import annotations

import asyncio
from collections import deque
import contextlib
import logging
import threading
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable, Protocol, Sequence

from ..protocol import ble as B
from ..protocol import limits as L
from ..protocol import messages as M
from .base import BLE_AUDIO_PROFILE, Incoming, LinkClosed, dump_json, parse_text
from .ble_framing import Reassembler, fragment

log = logging.getLogger(__name__)

NotifyCallback = Callable[[Any, bytearray], None]


class GattClient(Protocol):
    """What the bridge needs from a connected BLE client."""

    @property
    def mtu_size(self) -> int: ...

    @property
    def is_connected(self) -> bool: ...

    async def start_notify(self, char: str, callback: NotifyCallback) -> None: ...

    async def stop_notify(self, char: str) -> None: ...

    async def write_gatt_char(self, char: str, data: bytes, response: bool = False) -> None: ...

    async def read_gatt_char(self, char: str) -> bytearray: ...

    async def disconnect(self) -> None: ...


@dataclass
class BleLinkStats:
    tx_messages: int = 0
    tx_fragments: int = 0
    tx_bytes: int = 0
    rx_messages: int = 0
    rx_fragments: int = 0
    rx_bytes: int = 0
    rx_errors: int = 0
    sizes: list[int] = field(default_factory=list)


class BleLink:
    """One device over GATT. Control and audio travel on their own
    characteristics; each direction is fragmented and reassembled with the
    framing from PROTOCOL.md section 10. Writes are serialised: one in
    flight at a time, in order."""

    #: Section 10: adpcm both ways, 20 ms chunks, 600 ms preroll, ahead near play_buf - 1000.
    audio_profile = BLE_AUDIO_PROFILE

    def __init__(self, client: GattClient, address: str, *, mtu: int | None = None) -> None:
        self._client = client
        self._address = address
        size = mtu or int(getattr(client, "mtu_size", 0) or 0)
        self.mtu = max(B.MIN_MTU, size or B.MIN_MTU)
        self._queue: asyncio.Queue[Incoming | None] = asyncio.Queue()
        self._ctrl = Reassembler()
        self._audio = Reassembler()
        # Two write lanes: control messages leave before queued audio, so a
        # screen update or `audio.stop` is not stuck behind the seconds of
        # speech the pacer sent ahead. `audio.play` and `audio.end` travel in
        # the audio lane to keep their order relative to the frames.
        self._ctrl_lane: deque[tuple[str, Sequence[bytes], asyncio.Future[None]]] = deque()
        self._audio_lane: deque[tuple[str, Sequence[bytes], asyncio.Future[None]]] = deque()
        self._tx_wakeup: asyncio.Event | None = None
        self._writer: asyncio.Task[None] | None = None
        self._ctrl_counter = 0
        self._audio_counter = 0
        self._closed = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread = threading.get_ident()
        self.stats = BleLinkStats()

    @property
    def peer(self) -> str:
        return f"ble:{self._address}"

    # -- lifecycle

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._thread = threading.get_ident()
        self._ensure_writer()
        await self._client.start_notify(B.CTRL_TX_UUID, self._on_ctrl)
        await self._client.start_notify(B.AUDIO_TX_UUID, self._on_audio)
        log.info("%s: notifications on, mtu %d", self.peer, self.mtu)

    def on_disconnected(self, *_: Any) -> None:
        """bleak's ``disconnected_callback``: end the incoming stream."""
        self._closed = True
        self._post(None)

    async def close(self) -> None:
        self._closed = True
        self._post(None)
        self._fail_pending(LinkClosed())
        if self._writer is not None and not self._writer.done():
            self._writer.cancel()
            with contextlib.suppress(BaseException):
                await self._writer
        for char in (B.CTRL_TX_UUID, B.AUDIO_TX_UUID):
            with contextlib.suppress(Exception):
                await self._client.stop_notify(char)
        with contextlib.suppress(Exception):
            await self._client.disconnect()

    # -- incoming

    def _post(self, item: Incoming | None) -> None:
        if self._loop is not None and threading.get_ident() != self._thread:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, item)
        else:
            self._queue.put_nowait(item)

    def _on_ctrl(self, _sender: Any, data: bytearray) -> None:
        self._on_fragment(self._ctrl, bytes(data), audio=False)

    def _on_audio(self, _sender: Any, data: bytearray) -> None:
        self._on_fragment(self._audio, bytes(data), audio=True)

    def _on_fragment(self, reassembler: Reassembler, frag: bytes, *, audio: bool) -> None:
        self.stats.rx_fragments += 1
        self.stats.rx_bytes += len(frag)
        for event in reassembler.feed(frag):
            if event.kind == "message":
                self.stats.rx_messages += 1
                if audio or event.channel == B.CHANNEL_AUDIO:
                    self._post(Incoming(audio=event.data))
                else:
                    self._post(parse_text(event.data.decode("utf-8", "replace")))
            else:
                self.stats.rx_errors += 1
                log.warning("%s: %s: %s", self.peer, event.code, event.msg)
                if self._loop is not None and not self._closed:
                    self._loop.call_soon_threadsafe(self._report_error, event.code, event.msg)

    def _report_error(self, code: str, msg: str) -> None:
        asyncio.ensure_future(self._send_error(code, msg))

    async def _send_error(self, code: str, msg: str) -> None:
        with contextlib.suppress(Exception):
            await self.send_json(M.Error(code=code, msg=msg[:80]).to_dict())

    def __aiter__(self) -> AsyncIterator[Incoming]:
        return self

    async def __anext__(self) -> Incoming:
        item = await self._queue.get()
        if item is None:
            self._closed = True
            raise StopAsyncIteration
        return item

    # -- outgoing

    async def send_json(self, msg: dict[str, Any]) -> None:
        await self._send_json(msg, check=True)

    async def send_json_unchecked(self, msg: dict[str, Any]) -> None:
        """For the acceptance checker only: send JSON over the size limit so
        the device's `too_big` path can be exercised on the air."""
        await self._send_json(msg, check=False)

    async def _send_json(self, msg: dict[str, Any], *, check: bool) -> None:
        data = dump_json(msg).encode("utf-8")
        if check and len(data) > L.MAX_JSON_BYTES:
            raise ValueError(f"message of {len(data)} bytes exceeds {L.MAX_JSON_BYTES}")
        self.stats.sizes.append(len(data))
        frags = fragment(B.CHANNEL_CTRL, data, self.mtu, self._ctrl_counter)
        self._ctrl_counter = (self._ctrl_counter + len(frags)) % B.COUNTER_MOD
        audio_lane = msg.get("t") in ("audio.play", "audio.end")
        await self._enqueue(self._audio_lane if audio_lane else self._ctrl_lane, B.CTRL_RX_UUID, frags)

    async def send_audio(self, data: bytes) -> None:
        frags = fragment(B.CHANNEL_AUDIO, bytes(data), self.mtu, self._audio_counter)
        self._audio_counter = (self._audio_counter + len(frags)) % B.COUNTER_MOD
        await self._enqueue(self._audio_lane, B.AUDIO_RX_UUID, frags)

    async def _enqueue(self, lane: deque[tuple[str, Sequence[bytes], asyncio.Future[None]]], char: str,
                       frags: Sequence[bytes]) -> None:
        if self._closed:
            raise LinkClosed()
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
            self._thread = threading.get_ident()
        done: asyncio.Future[None] = loop.create_future()
        lane.append((char, frags, done))
        self._ensure_writer()
        assert self._tx_wakeup is not None
        self._tx_wakeup.set()
        await done

    def _ensure_writer(self) -> None:
        if self._tx_wakeup is None:
            self._tx_wakeup = asyncio.Event()
        if self._writer is None or self._writer.done():
            self._writer = asyncio.create_task(self._write_loop(), name=f"ble-writer {self._address}")

    async def _write_loop(self) -> None:
        assert self._tx_wakeup is not None
        while not self._closed:
            if not self._ctrl_lane and not self._audio_lane:
                self._tx_wakeup.clear()
                await self._tx_wakeup.wait()
                continue
            char, frags, done = (self._ctrl_lane or self._audio_lane).popleft()
            try:
                for frag in frags:
                    await self._client.write_gatt_char(char, frag, response=False)
                    self.stats.tx_fragments += 1
                    self.stats.tx_bytes += len(frag)
                self.stats.tx_messages += 1
                if not done.done():
                    done.set_result(None)
            except Exception as exc:
                if not self._client.is_connected:
                    self._closed = True
                    self._post(None)
                    err = LinkClosed()
                    err.__cause__ = exc
                    if not done.done():
                        done.set_exception(err)
                    self._fail_pending(LinkClosed())
                    return
                if not done.done():
                    done.set_exception(exc)

    def _fail_pending(self, exc: BaseException) -> None:
        for lane in (self._ctrl_lane, self._audio_lane):
            while lane:
                _, _, done = lane.popleft()
                if not done.done():
                    done.set_exception(exc)

    # -- device info

    async def read_info(self) -> dict[str, Any] | None:
        try:
            raw = await self._client.read_gatt_char(B.INFO_UUID)
        except Exception as exc:
            log.debug("%s: no INFO characteristic (%s)", self.peer, exc)
            return None
        incoming = parse_text(bytes(raw).decode("utf-8", "replace"))
        self.adopt_mtu(incoming.json)
        return incoming.json

    def adopt_mtu(self, info: dict[str, Any] | None) -> None:
        """Take the negotiated ATT MTU from the device's INFO (it is what the
        device saw in the exchange) or from the client, whichever is larger
        than what we have: bleak on Windows can still report 23 right after a
        connect that reused the cached services, and fragmenting at 23 starves
        the audio."""
        reported = int(getattr(self._client, "mtu_size", 0) or 0)
        from_info = int((info or {}).get("mtu") or 0) if isinstance(info, dict) else 0
        best = max(self.mtu, reported, from_info)
        if best != self.mtu:
            log.info("%s: mtu %d -> %d (%s)", self.peer, self.mtu, best, "device info" if best == from_info else "client")
            self.mtu = best


DisconnectCallback = Callable[..., None]
#: ``connect(on_disconnected)`` returns a connected client and its address. The
#: callback must be given to the client at construction (bleak >= 1.0 has no
#: ``set_disconnected_callback``), which is why the connector receives it.
Connector = Callable[[DisconnectCallback], Awaitable[tuple[GattClient, str]]]


class _DisconnectHook:
    """Handed to the connector as bleak's ``disconnected_callback`` (bleak
    passes the client as the only argument); forwards to the BleLink the
    bridge builds after ``connect`` returns. Bound per connection so a late
    callback from an old client can never end a newer link."""

    def __init__(self) -> None:
        self.target: Callable[[], None] | None = None
        self.fired = False

    def __call__(self, *_: Any) -> None:
        self.fired = True
        if self.target is not None:
            self.target()

    def bind(self, target: Callable[[], None]) -> None:
        self.target = target
        if self.fired:                                # dropped before the link existed
            target()


class BleBridge:
    """Connects to a device (``connect(on_disconnected)`` returns a
    connected client and its address), wraps it in a ``BleLink`` and lets
    the registry serve it; on disconnect it waits with the protocol's
    backoff and tries again until ``stop()``."""

    def __init__(self, registry: Any, connect: Connector, *, mtu: int | None = None,
                 backoff_s: Sequence[float] = L.RECONNECT_BACKOFF_S) -> None:
        self.registry = registry
        self.connect = connect
        self.mtu = mtu
        self.backoff_s = tuple(backoff_s)
        self._stop = asyncio.Event()
        self.link: BleLink | None = None
        self.sessions_served = 0

    def stop(self) -> None:
        self._stop.set()

    async def serve_once(self) -> None:
        hook = _DisconnectHook()
        client, address = await self.connect(hook)
        link = BleLink(client, address, mtu=self.mtu)
        self.link = link
        hook.bind(link.on_disconnected)
        await link.start()
        if not client.is_connected:
            link.on_disconnected()                    # dropped during connect/start: end the stream now
        info = await link.read_info()
        if info:
            log.info("%s: info %s", link.peer, info)
        self.sessions_served += 1
        try:
            await self.registry.handle(link)
        finally:
            await link.close()
            self.link = None

    async def run(self) -> None:
        attempt = 0
        while not self._stop.is_set():
            try:
                await self.serve_once()
                attempt = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("bridge: %s: %s", type(exc).__name__, exc)
                if "CharacteristicNotFound" in type(exc).__name__:
                    forget = getattr(self.connect, "forget_cache", None)
                    if forget is not None:
                        forget()
            if self._stop.is_set():
                break
            delay = self.backoff_s[min(attempt, len(self.backoff_s) - 1)]
            attempt += 1
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stop.wait(), delay)


class BleakConnector:
    """A ``Connector`` on bleak. The first connect scans for the device (by
    address, or by the service UUID and an optional name prefix); later
    connects reuse the device found, which lets Windows connect without a
    scan. ``forget_cache()`` makes the next connect ignore the host's GATT
    cache (a discovery cut short by a drop can leave a cache without our
    characteristics). bleak is imported lazily so the module stays importable
    without the ``ble`` extra."""

    def __init__(self, address: str | None, name: str | None, scan_s: float = 10.0) -> None:
        self.address = address
        self.name = name
        self.scan_s = scan_s
        self.device: Any = None
        self._uncached_next = False

    def forget_cache(self) -> None:
        self._uncached_next = True
        self.device = None

    async def _scan(self) -> Any:
        from bleak import BleakScanner

        if self.address:
            return await BleakScanner.find_device_by_address(self.address, timeout=self.scan_s)
        name = self.name

        def match(d: Any, ad: Any) -> bool:
            uuids = [u.lower() for u in (ad.service_uuids or [])]
            if B.SERVICE_UUID in uuids:
                return not name or (d.name or "").lower().startswith(name.lower())
            return bool(name) and (d.name or "").lower().startswith(name.lower())

        return await BleakScanner.find_device_by_filter(match, timeout=self.scan_s)

    async def __call__(self, on_disconnected: Any) -> tuple[Any, str]:
        from bleak import BleakClient

        device = self.device
        fresh = device is None
        if fresh:
            device = await self._scan()
            if device is None:
                raise RuntimeError("no device found (is it advertising and unpaired/bonded with this computer?)")
        use_cache = not self._uncached_next
        self._uncached_next = False
        # The drop callback goes in at construction: bleak >= 1.0 has no
        # set_disconnected_callback, and without it the bridge would only
        # notice a lost device at the keepalive timeout (30 s).
        client = BleakClient(device, disconnected_callback=on_disconnected, winrt={"use_cached_services": use_cache})
        try:
            await client.connect()
        except Exception:
            if not fresh:
                self.device = None          # the remembered device went stale; scan next time
            raise
        self.device = device
        log.info("connected to %s (%s), mtu %s%s", device.name, device.address, getattr(client, "mtu_size", "?"),
                 "" if use_cache else " (fresh GATT discovery)")
        return client, device.address


def bleak_connector(address: str | None, name: str | None, scan_s: float = 10.0) -> "BleakConnector":
    return BleakConnector(address, name, scan_s)


__all__ = ["GattClient", "BleLink", "BleLinkStats", "BleBridge", "BleakConnector", "bleak_connector"]
