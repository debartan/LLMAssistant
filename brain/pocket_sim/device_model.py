"""The device half of docs/PROTOCOL.md in pure Python.

``DeviceModel`` holds exactly what a device holds (one screen, a status
bar, at most one popup, a playback stream, a capture stream), applies every
brain message, turns button and touch input into events, simulates audio
playback and emits device-to-brain messages through a callback. It does no
I/O and takes its time from a clock object, so the conformance tests, the
simulator renderers and the tools all share it.
"""

from __future__ import annotations

import time as _time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from pocket_brain.protocol import audio as A
from pocket_brain.protocol import limits as L
from pocket_brain.protocol.messages import ProtocolError, clip
from pocket_brain.transport.base import parse_text

Outgoing = Callable[[Any], None]      # receives a dict (JSON) or bytes (audio)
JsonDict = dict[str, Any]


class Clock:
    """Wall clock in milliseconds."""

    def now_ms(self) -> int:
        return int(_time.monotonic() * 1000)


class FakeClock(Clock):
    def __init__(self, start_ms: int = 0) -> None:
        self._now = start_ms

    def now_ms(self) -> int:
        return self._now

    def advance(self, ms: int) -> None:
        self._now += ms


@dataclass
class Playback:
    stream: int
    fmt: int
    preroll_ms: int
    buffered_ms: float = 0.0
    played_ms: float = 0.0
    started: bool = False
    ended: bool = False
    first_frame_at: int | None = None
    last_tick_ms: int = 0
    last_report_ms: int = 0
    underrun_reported: bool = False
    frames: int = 0


@dataclass
class Capture:
    stream: int
    fmt: int
    source: str                      # "ptt" or "brain"
    seq: int = 0


@dataclass
class Popup:
    pid: int
    text: str
    kind: str
    ok: str
    cancel: str
    timeout_ms: int | None
    shown_at: int
    focus: str = "ok"


@dataclass
class Screen:
    sid: int
    type: str
    title: str = ""
    ptt: str = "off"
    keys: list[str] = field(default_factory=list)
    # list
    items: list[JsonDict] = field(default_factory=list)
    sel: int = 0
    top: int = 0
    # text
    body: str = ""
    footer: str = ""
    follow: bool = False
    follow_active: bool = False
    scroll_line: int = 0
    # meter
    label: str = ""
    value: int = 0
    mode: str = "progress"
    text: str = ""
    # recording
    state: str = "recording"
    elapsed_base_ms: int = 0
    elapsed_from: int = 0
    lines: list[str] = field(default_factory=list)
    hint: str = ""


# The simulated device advertises the firmware's speaker buffer (4 s of
# playback) rather than the protocol's fallback for a hello without it.
SIM_PLAY_BUF_MS = 4000

DEFAULT_CAPS: JsonDict = {
    "mic": ["pcm16", "adpcm"], "spk": ["pcm16", "adpcm"], "rate": L.SAMPLE_RATE,
    "play_buf_ms": SIM_PLAY_BUF_MS, "max_msg": L.DEFAULT_MAX_MSG,
    "text_cap": L.DEFAULT_TEXT_CAP, "rec_lines": L.DEFAULT_REC_LINES,
    "list_max": L.DEFAULT_LIST_MAX, "input": ["buttons", "touch", "ptt"],
    "routes": ["device"], "screens": ["list", "text", "popup", "meter", "recording"],
}
DEFAULT_SCREEN: JsonDict = {"w": 184, "h": 224, "cols": 30, "rows": 16}


class DeviceModel:
    """See the module docstring. Methods starting with ``handle`` take brain
    messages; the others are the device's own input and time."""

    PLAY_START_FALLBACK_MS = 150     # start even if preroll was not reached

    def __init__(self, send: Outgoing, clock: Clock | None = None, *,
                 dev: str = "sim-0001", fw: str = "sim-0.1", model: str = "sim",
                 caps: JsonDict | None = None, settings: JsonDict | None = None,
                 battery: JsonDict | None = None, auth: str | None = None,
                 header_px: int = 16, row_px: int = 24, rows_visible: int = 12) -> None:
        self._send = send
        self.clock = clock or Clock()
        self.dev, self.fw, self.model = dev, fw, model
        self.caps: JsonDict = {**DEFAULT_CAPS, **(caps or {})}
        self.screen_info: JsonDict = dict(DEFAULT_SCREEN)
        self.settings: JsonDict = {"brightness": 80, "volume": 70, "input_mode": "both", **(settings or {})}
        self.battery: JsonDict = {"pct": -1, "charging": False, "usb": True, **(battery or {})}
        self.auth = auth
        self.header_px, self.row_px, self.rows_visible = header_px, row_px, rows_visible

        self.session: str | None = None
        self.welcome: JsonDict | None = None
        self.connected = False
        self.closed_reason: str | None = None
        self.brain_time: tuple[int, int] | None = None     # (time, tz_offset_min)

        self.screen: Screen | None = None
        self.popup: Popup | None = None
        self.status: JsonDict = {"text": "", "busy": False}
        self.local_screen: str | None = None

        self.play: Playback | None = None
        self.capture: Capture | None = None
        self._next_ptt_stream = L.DEVICE_STREAM_MIN
        self._select_down_at: int | None = None
        self._ptt_consumed_press = False

        self.last_sent_ms = self.clock.now_ms()
        self.last_rx_ms = self.clock.now_ms()
        self.stale_updates = 0
        self.dropped_audio = 0
        self.unknown_types = 0
        self.errors_received: list[JsonDict] = []
        self.dropped_toasts = 0            # error show:true while a brain popup was pending
        self.sent_log: list[Any] = []

    # ------------------------------------------------------------ output

    def _emit(self, msg: Any) -> None:
        self.last_sent_ms = self.clock.now_ms()
        self.sent_log.append(msg)
        self._send(msg)

    def _event(self, t: str, **fields: Any) -> None:
        self._emit({"t": t, **fields})

    def _error(self, code: str, msg: str, ref: str | None = None) -> None:
        payload: JsonDict = {"t": "error", "code": code, "msg": msg[:80]}
        if ref:
            payload["ref"] = ref
        self._emit(payload)

    # --------------------------------------------------------- handshake

    def hello_message(self) -> JsonDict:
        msg: JsonDict = {
            "t": "hello", "proto": L.PROTO_VERSION, "dev": self.dev, "fw": self.fw, "model": self.model,
            "screen": dict(self.screen_info), "caps": dict(self.caps),
            "settings": dict(self.settings), "battery": dict(self.battery),
        }
        if self.session:
            msg["session"] = self.session
        if self.auth:
            msg["auth"] = self.auth
        return msg

    def start(self) -> None:
        """Send hello; call right after the transport connects."""
        self.last_rx_ms = self.clock.now_ms()
        self._emit(self.hello_message())

    def disconnect(self) -> None:
        """Transport dropped: section 8 says what the device does."""
        self.connected = False
        self.welcome = None
        self.play = None
        self.capture = None
        self._select_down_at = None
        self._ptt_consumed_press = False
        self.screen = None
        self.popup = None
        self.status = {"text": "", "busy": False}

    # ---------------------------------------------------- brain messages

    def handle_text(self, text: str) -> None:
        """A text frame as received; checks size and JSON before dispatching."""
        size = len(text.encode("utf-8"))
        max_msg = int(self.caps.get("max_msg", L.MAX_JSON_BYTES))
        if size > max_msg:
            self._error("too_big", f"{size} > {max_msg}")
            return
        incoming = parse_text(text)
        if incoming.error:
            self._error("bad_json", "not a JSON object")
            return
        assert incoming.json is not None
        self.handle(incoming.json)

    def handle(self, msg: JsonDict) -> None:
        """A brain-to-device JSON message."""
        self.last_rx_ms = self.clock.now_ms()
        t = msg.get("t")
        if not isinstance(t, str):
            self._error("bad_field", "message without a string t")
            return
        handler = getattr(self, "_on_" + t.replace(".", "_"), None)
        if handler is None:
            self.unknown_types += 1
            return
        try:
            handler(msg)
        except ProtocolError as exc:
            self._error(exc.code, exc.msg, t)
        except (KeyError, TypeError, ValueError) as exc:
            # A missing or mistyped field in an otherwise known message
            # (section 7: report bad_field, keep the connection).
            self._error("bad_field", f"{t}: {type(exc).__name__} {exc}", t)

    # -- connection level

    def _on_welcome(self, m: JsonDict) -> None:
        if m.get("proto") != L.PROTO_VERSION:
            self._error("proto", f"unsupported proto {m.get('proto')}")
            return
        session = m.get("session")
        if not isinstance(session, str) or not 1 <= len(session) <= L.MAX_SESSION_TOKEN_CHARS:
            # The device keeps the token in a fixed buffer (section 2).
            raise ProtocolError("bad_field", f"session must be 1-{L.MAX_SESSION_TOKEN_CHARS} chars")
        self.welcome = m
        self.session = session
        self.connected = True
        if "time" in m:
            self.brain_time = (int(m["time"]), int(m.get("tz_offset_min", 0)))

    def _on_bye(self, m: JsonDict) -> None:
        self.connected = False
        self.closed_reason = str(m.get("reason", "bye"))

    def _on_ping(self, m: JsonDict) -> None:
        reply: JsonDict = {"t": "pong"}
        if "ts" in m:
            reply["ts"] = m["ts"]
        self._emit(reply)

    def _on_pong(self, m: JsonDict) -> None:
        pass

    def _on_time(self, m: JsonDict) -> None:
        self.brain_time = (int(m["time"]), int(m.get("tz_offset_min", 0)))

    def _on_error(self, m: JsonDict) -> None:
        self.errors_received.append(m)
        if not m.get("show"):
            return
        if self.popup is not None and self.popup.pid:
            # Section 7: a toast never covers a pending brain popup; the
            # question stays up and the toast is dropped (firmware does the same).
            self.dropped_toasts += 1
            return
        self.popup = Popup(pid=0, text=str(m.get("msg", "Error")), kind="toast", ok="", cancel="",
                           timeout_ms=1500, shown_at=self.clock.now_ms())

    def _on_status_set(self, m: JsonDict) -> None:
        if "text" in m:
            self.status["text"] = clip(str(m["text"]), L.MAX_STATUS_TEXT)
        if "busy" in m:
            self.status["busy"] = bool(m["busy"])

    # -- screens

    def _current(self, m: JsonDict) -> Screen | None:
        if self.screen is None or m.get("sid") != self.screen.sid:
            self.stale_updates += 1
            return None
        return self.screen

    def _on_screen_show(self, m: JsonDict) -> None:
        kind = m.get("type")
        if kind not in self.caps["screens"]:
            raise ProtocolError("bad_field", f"unsupported screen type {kind}")
        now = self.clock.now_ms()
        s = Screen(sid=int(m["sid"]), type=str(kind), title=str(m.get("title", "")),
                   ptt=str(m.get("ptt", "off")), keys=list(m.get("keys", [])))
        if kind == "list":
            s.items = [dict(x) for x in m.get("items", [])]
            s.sel = int(m.get("sel", 0)) if s.items else 0
            s.sel = max(0, min(s.sel, len(s.items) - 1)) if s.items else 0
            self._keep_sel_visible(s)
        elif kind == "text":
            s.body = str(m.get("body", ""))
            s.footer = str(m.get("footer", ""))
            s.follow = bool(m.get("follow", False))
            s.follow_active = s.follow
            self._trim_text(s)
            self._scroll_to_follow(s)
        elif kind == "meter":
            s.label = str(m.get("label", ""))
            s.value = int(m.get("value", 0))
            s.mode = str(m.get("mode", "progress"))
            s.text = str(m.get("text", ""))
        elif kind == "recording":
            s.state = str(m.get("state", "recording"))
            s.elapsed_base_ms = int(m.get("elapsed_ms", 0))
            s.elapsed_from = now
            s.lines = [str(x) for x in m.get("lines", [])][-int(self.caps["rec_lines"]):]
            s.hint = str(m.get("hint", ""))
        self.screen = s
        if not self._ptt_consumed_press:
            # A press that has not become a hold is dropped so the release
            # does not select on a screen the user did not see; a hold that
            # already started push-to-talk keeps its release so it still
            # emits the stop (with the new sid; the brain addresses a stop by
            # its stream).
            self._select_down_at = None

    def _on_list_items(self, m: JsonDict) -> None:
        s = self._current(m)
        if s is None or s.type != "list":
            return
        s.items = [dict(x) for x in m.get("items", [])]
        if "sel" in m:
            s.sel = int(m["sel"])
        s.sel = max(0, min(s.sel, len(s.items) - 1)) if s.items else 0
        self._keep_sel_visible(s)

    def _on_list_item(self, m: JsonDict) -> None:
        s = self._current(m)
        if s is None or s.type != "list":
            return
        idx = int(m["idx"])
        if 0 <= idx < len(s.items):
            for key in ("label", "value"):
                if key in m:
                    s.items[idx][key] = m[key]

    def _on_list_sel(self, m: JsonDict) -> None:
        s = self._current(m)
        if s is None or s.type != "list":
            return
        if s.items:
            s.sel = max(0, min(int(m["idx"]), len(s.items) - 1))
            self._keep_sel_visible(s)

    def _on_text_append(self, m: JsonDict) -> None:
        s = self._current(m)
        if s is None or s.type != "text":
            return
        s.body += str(m["text"])
        self._trim_text(s)
        self._scroll_to_follow(s)

    def _on_text_body(self, m: JsonDict) -> None:
        s = self._current(m)
        if s is None or s.type != "text":
            return
        s.body = str(m["body"])
        s.follow_active = s.follow
        self._trim_text(s)
        self._scroll_to_follow(s)

    def _on_text_title(self, m: JsonDict) -> None:
        s = self._current(m)
        if s is not None:
            s.title = str(m["title"])

    def _on_text_footer(self, m: JsonDict) -> None:
        s = self._current(m)
        if s is not None and s.type == "text":
            s.footer = str(m["footer"])

    def _on_meter_set(self, m: JsonDict) -> None:
        s = self._current(m)
        if s is None or s.type != "meter":
            return
        if "value" in m:
            s.value = int(m["value"])
        if "label" in m:
            s.label = str(m["label"])
        if "text" in m:
            s.text = str(m["text"])

    def _on_rec_line(self, m: JsonDict) -> None:
        s = self._current(m)
        if s is None or s.type != "recording":
            return
        text = str(m["text"])
        if m.get("replace") and s.lines:
            s.lines[-1] = text
        else:
            s.lines.append(text)
        del s.lines[:-int(self.caps["rec_lines"])]

    def _on_rec_lines(self, m: JsonDict) -> None:
        s = self._current(m)
        if s is None or s.type != "recording":
            return
        s.lines = [str(x) for x in m.get("lines", [])][-int(self.caps["rec_lines"]):]

    def _on_rec_state(self, m: JsonDict) -> None:
        s = self._current(m)
        if s is None or s.type != "recording":
            return
        now = self.clock.now_ms()
        if s.state == "recording" and m["state"] != "recording":
            s.elapsed_base_ms += now - s.elapsed_from
        elif s.state != "recording" and m["state"] == "recording":
            s.elapsed_from = now
        s.state = str(m["state"])
        if "hint" in m:
            s.hint = str(m["hint"])

    def _on_popup_show(self, m: JsonDict) -> None:
        self.popup = Popup(pid=int(m["pid"]), text=str(m["text"]), kind=str(m.get("kind", "toast")),
                           ok=str(m.get("ok", "OK")), cancel=str(m.get("cancel", "Cancel")),
                           timeout_ms=m.get("timeout_ms"), shown_at=self.clock.now_ms())

    def _on_popup_hide(self, m: JsonDict) -> None:
        if self.popup is None or self.popup.pid != m.get("pid"):
            self.stale_updates += 1
            return
        self.popup = None

    # -- audio control

    def _on_mic_start(self, m: JsonDict) -> None:
        fmt = A.FORMAT_CODES.get(str(m.get("fmt", "pcm16")))
        if fmt is None or A.FORMAT_NAMES[fmt] not in self.caps["mic"]:
            raise ProtocolError("bad_audio", f"unsupported mic format {m.get('fmt')}")
        self.capture = Capture(stream=int(m["stream"]), fmt=fmt, source="brain")

    def _on_mic_stop(self, m: JsonDict) -> None:
        if self.capture and self.capture.stream == m.get("stream"):
            self.capture = None

    def _on_audio_play(self, m: JsonDict) -> None:
        fmt = A.FORMAT_CODES.get(str(m.get("fmt", "pcm16")))
        if fmt is None or A.FORMAT_NAMES[fmt] not in self.caps["spk"]:
            raise ProtocolError("bad_audio", f"unsupported speaker format {m.get('fmt')}")
        now = self.clock.now_ms()
        self.play = Playback(stream=int(m["stream"]), fmt=fmt,
                             preroll_ms=int(m.get("preroll_ms", L.DEFAULT_PREROLL_MS)),
                             last_tick_ms=now, last_report_ms=now)

    def _on_audio_end(self, m: JsonDict) -> None:
        if self.play and self.play.stream == m.get("stream"):
            self.play.ended = True
            if not self.play.started:
                self.play.started = True
                self.play.last_tick_ms = self.clock.now_ms()

    def _on_audio_stop(self, m: JsonDict) -> None:
        if self.play is None:
            return
        if "stream" in m and m["stream"] != self.play.stream:
            return
        p = self.play
        self.play = None
        self._event("ev.audio", stream=p.stream, state="stopped",
                    played_ms=int(p.played_ms), buffered_ms=0)

    def _on_settings_set(self, m: JsonDict) -> None:
        changed: JsonDict = {}
        for key in ("brightness", "volume", "input_mode"):
            if key in m and self.settings.get(key) != m[key]:
                self.settings[key] = m[key]
                changed[key] = m[key]
        if changed:
            self._event("ev.settings", **changed)

    # ---------------------------------------------------- audio messages

    def handle_audio(self, data: bytes) -> None:
        """A binary (speaker) message from the brain."""
        self.last_rx_ms = self.clock.now_ms()
        try:
            header, payload = A.unpack_audio(data)
        except ProtocolError as exc:
            self._error(exc.code, exc.msg)
            return
        p = self.play
        if p is None or header.stream != p.stream or header.fmt != p.fmt:
            self.dropped_audio += 1
            return
        try:
            p.buffered_ms += A.payload_duration_ms(header.fmt, payload)
        except ProtocolError as exc:
            self._error(exc.code, exc.msg)
            return
        p.frames += 1
        if p.first_frame_at is None:
            p.first_frame_at = self.clock.now_ms()
        if p.buffered_ms > 0:
            p.underrun_reported = False

    def mic_frame(self, pcm: bytes, encoder: A.AdpcmEncoder | None = None) -> None:
        """Feed one 20 ms microphone frame; sent only while capturing."""
        c = self.capture
        if c is None:
            return
        payload = A.encode_for(c.fmt, pcm, encoder)
        self._emit(A.pack_audio(c.fmt, c.stream, c.seq, payload))
        c.seq = (c.seq + 1) & 0xFFFF

    # ------------------------------------------------------------- time

    def tick(self) -> None:
        """Advance time-driven behaviour. Call often (every 10-50 ms)."""
        now = self.clock.now_ms()
        self._tick_ptt(now)
        self._tick_popup(now)
        self._tick_playback(now)
        self._tick_keepalive(now)

    def _tick_ptt(self, now: int) -> None:
        s = self.screen
        if s is None or self._select_down_at is None or self.popup is not None:
            return
        if s.ptt == "hold" and now - self._select_down_at >= L.PTT_HOLD_MS and not self._ptt_consumed_press:
            self._ptt_consumed_press = True
            self._ptt_start()

    def _tick_popup(self, now: int) -> None:
        p = self.popup
        # timeout_ms applies to either kind; expiry answers "timeout".
        if p and p.timeout_ms is not None and now - p.shown_at >= p.timeout_ms:
            self.popup = None
            if p.pid:
                self._event("ev.popup", pid=p.pid, result="timeout")

    def _tick_playback(self, now: int) -> None:
        p = self.play
        if p is None:
            return
        if not p.started:
            waited = now - p.first_frame_at if p.first_frame_at is not None else -1
            if p.buffered_ms >= p.preroll_ms or (waited >= self.PLAY_START_FALLBACK_MS and p.buffered_ms > 0):
                p.started = True
                p.last_tick_ms = now
                p.last_report_ms = now
            return
        dt = now - p.last_tick_ms
        p.last_tick_ms = now
        consume = min(float(dt), p.buffered_ms)
        p.played_ms += consume
        p.buffered_ms -= consume
        if p.buffered_ms <= 0.0:
            p.buffered_ms = 0.0
            if p.ended:
                self.play = None
                self._event("ev.audio", stream=p.stream, state="done", played_ms=int(p.played_ms), buffered_ms=0)
                return
            if dt > consume and not p.underrun_reported and p.frames > 0:
                p.underrun_reported = True
                self._event("ev.audio", stream=p.stream, state="underrun",
                            played_ms=int(p.played_ms), buffered_ms=0)
        if now - p.last_report_ms >= L.AUDIO_REPORT_MS:
            p.last_report_ms = now
            self._event("ev.audio", stream=p.stream, state="playing",
                        played_ms=int(p.played_ms), buffered_ms=int(p.buffered_ms))

    def _tick_keepalive(self, now: int) -> None:
        if not self.connected or self.welcome is None:
            return
        keepalive_ms = int(self.welcome.get("keepalive_s", L.DEFAULT_KEEPALIVE_S)) * 1000
        if now - self.last_sent_ms >= keepalive_ms:
            self._emit({"t": "ping", "ts": now})
        if now - self.last_rx_ms >= keepalive_ms * L.KEEPALIVE_MISSES:
            self.connected = False
            self.closed_reason = "keepalive"

    # ------------------------------------------------------------ input

    def press(self, key: str) -> None:
        """A short press of a logical key: up, down, select, back, long."""
        if self.popup is not None:
            self._popup_key(key)
            return
        s = self.screen
        if s is None:
            return
        if key == "select" and s.ptt == "toggle":
            if self.capture and self.capture.source == "ptt":
                self._ptt_stop()
            else:
                self._ptt_start()
            return
        forced = key in s.keys
        if s.type == "list":
            if key in ("up", "down") and not forced:
                self._move(s, -1 if key == "up" else 1)
                return
            if key == "select":
                if s.items:
                    item = s.items[s.sel]
                    self._event("ev.select", sid=s.sid, idx=s.sel, id=str(item.get("id", "")))
                return
        elif s.type == "text":
            if key in ("up", "down") and not forced:
                self._scroll(s, -3 if key == "up" else 3)
                return
        elif s.type == "recording":
            if key in ("up", "down") and not forced:
                return
        self._event("ev.key", sid=s.sid, key=key)

    def select_down(self) -> None:
        """Select pressed; with ``ptt: hold`` the hold becomes push-to-talk."""
        if self.popup is not None or self.screen is None:
            self.press("select")
            return
        if self.screen.ptt == "hold":
            self._select_down_at = self.clock.now_ms()
            self._ptt_consumed_press = False
        else:
            self.press("select")

    def select_up(self) -> None:
        if self._select_down_at is None:
            return
        self._select_down_at = None
        if self._ptt_consumed_press:
            self._ptt_consumed_press = False
            self._ptt_stop()
        else:
            self.press("select")

    def tap(self, x: int, y: int) -> None:
        if self.popup is not None:
            self._popup_key("select")
            return
        s = self.screen
        if s is None:
            return
        if s.type == "list" and s.items and y >= self.header_px:
            row = s.top + (y - self.header_px) // self.row_px
            if 0 <= row < len(s.items):
                s.sel = row
                self._keep_sel_visible(s)
                self._event("ev.select", sid=s.sid, idx=row, id=str(s.items[row].get("id", "")))
                return
        if s.ptt == "toggle":
            self.press("select")
            return
        self._event("ev.tap", sid=s.sid, x=int(x), y=int(y))

    def long_press(self, x: int = 0, y: int = 0) -> None:
        """A long touch on the body: push-to-talk on PTT screens, else ``long``."""
        s = self.screen
        if self.popup is not None or s is None:
            return
        if s.ptt in ("hold", "toggle"):
            if self.capture and self.capture.source == "ptt":
                self._ptt_stop()
            else:
                self._ptt_start()
            return
        self._event("ev.key", sid=s.sid, key="long")

    def _popup_key(self, key: str) -> None:
        p = self.popup
        assert p is not None
        if p.kind == "toast":
            if key in ("select", "back"):
                self.popup = None
                if p.pid:
                    self._event("ev.popup", pid=p.pid, result="back" if key == "back" else "ok")
            return
        if key in ("up", "down"):
            p.focus = "cancel" if p.focus == "ok" else "ok"
        elif key == "select":
            self.popup = None
            self._event("ev.popup", pid=p.pid, result=p.focus)
        elif key == "back":
            self.popup = None
            self._event("ev.popup", pid=p.pid, result="back")

    def _ptt_start(self) -> None:
        s = self.screen
        if s is None or (self.capture and self.capture.source == "ptt"):
            return
        fmt = A.FORMAT_CODES[str((self.welcome or {}).get("audio", {}).get("mic", "pcm16"))]
        stream = self._next_ptt_stream
        self._next_ptt_stream = stream + 1 if stream < L.DEVICE_STREAM_MAX else L.DEVICE_STREAM_MIN
        self.capture = Capture(stream=stream, fmt=fmt, source="ptt")
        self._event("ev.ptt", sid=s.sid, state="start", stream=stream)

    def _ptt_stop(self) -> None:
        c = self.capture
        if c is None or c.source != "ptt" or self.screen is None:
            return
        self.capture = None
        self._event("ev.ptt", sid=self.screen.sid, state="stop", stream=c.stream)

    # ---------------------------------------------------- local actions

    def set_setting(self, **changes: Any) -> None:
        self.settings.update(changes)
        self._event("ev.settings", **changes)

    def set_battery(self, pct: int, charging: bool = False, usb: bool = False) -> None:
        self.battery = {"pct": pct, "charging": charging, "usb": usb}
        self._event("ev.battery", pct=pct, charging=charging, usb=usb)

    def enter_local(self, screen: str) -> None:
        self.local_screen = screen
        self._event("ev.local", screen=screen)

    def leave_local(self) -> None:
        self.local_screen = None
        self._event("ev.local", screen=None)

    # ------------------------------------------------------------ helpers

    @property
    def current_sid(self) -> int | None:
        return self.screen.sid if self.screen else None

    def elapsed_ms(self) -> int:
        s = self.screen
        if s is None or s.type != "recording":
            return 0
        if s.state == "recording":
            return s.elapsed_base_ms + (self.clock.now_ms() - s.elapsed_from)
        return s.elapsed_base_ms

    def visible_lines(self) -> list[str]:
        s = self.screen
        if s is None or s.type != "text":
            return []
        lines = s.body.split("\n")
        return lines[s.scroll_line:s.scroll_line + self.rows_visible]

    def _move(self, s: Screen, delta: int) -> None:
        if not s.items:
            return
        s.sel = (s.sel + delta) % len(s.items)
        self._keep_sel_visible(s)

    def _keep_sel_visible(self, s: Screen) -> None:
        if s.sel < s.top:
            s.top = s.sel
        elif s.sel >= s.top + self.rows_visible:
            s.top = s.sel - self.rows_visible + 1

    def _scroll(self, s: Screen, delta: int) -> None:
        nlines = len(s.body.split("\n"))
        max_top = max(0, nlines - self.rows_visible)
        s.scroll_line = max(0, min(max_top, s.scroll_line + delta))
        s.follow_active = s.follow and s.scroll_line >= max_top

    def _scroll_to_follow(self, s: Screen) -> None:
        if s.follow_active:
            nlines = len(s.body.split("\n"))
            s.scroll_line = max(0, nlines - self.rows_visible)

    def _trim_text(self, s: Screen) -> None:
        cap = int(self.caps["text_cap"])
        if len(s.body) <= cap:
            return
        cut = len(s.body) - cap
        nl = s.body.find("\n", cut)
        s.body = s.body[nl + 1:] if 0 <= nl < len(s.body) - 1 else s.body[cut:]
        s.scroll_line = 0 if not s.follow_active else s.scroll_line
