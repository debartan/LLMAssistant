from typing import Any

import pytest

from pocket_brain.protocol import audio as A
from pocket_brain.protocol import limits as L
from pocket_sim.device_model import DeviceModel, FakeClock


class Harness:
    def __init__(self, clock: FakeClock, **kw: Any) -> None:
        self.out: list[Any] = []
        self.dev = DeviceModel(self.out.append, clock, **kw)
        self.clock = clock

    def connect(self, **welcome: Any) -> None:
        self.dev.start()
        self.dev.handle({"t": "welcome", "proto": 1, "brain": "test", "session": "s-1",
                         "audio": {"mic": "pcm16", "spk": "pcm16", "rate": 16000, "chunk_ms": 40,
                                   "preroll_ms": 200, "ahead_ms": 1500},
                         "keepalive_s": 10, **welcome})
        self.out.clear()

    def events(self, t: str | None = None) -> list[dict]:
        msgs = [m for m in self.out if isinstance(m, dict)]
        return [m for m in msgs if t is None or m["t"] == t]

    def audio(self) -> list[bytes]:
        return [m for m in self.out if isinstance(m, bytes)]

    def advance(self, ms: int, step: int = 10) -> None:
        for _ in range(ms // step):
            self.clock.advance(step)
            self.dev.tick()


@pytest.fixture
def h(clock: FakeClock) -> Harness:
    harness = Harness(clock)
    harness.connect()
    return harness


LIST = {"t": "screen.show", "sid": 4, "type": "list", "title": "Notes", "sel": 0,
        "items": [{"id": "new", "label": "+ New"}, {"id": "a", "label": "Alpha"}, {"id": "b", "label": "Beta"}]}
TEXT = {"t": "screen.show", "sid": 5, "type": "text", "title": "Chat", "body": "", "follow": True, "ptt": "hold"}


def test_hello_carries_caps_and_session(clock: FakeClock):
    out: list[Any] = []
    dev = DeviceModel(out.append, clock, auth="secret")
    dev.start()
    hello = out[0]
    assert hello["t"] == "hello" and hello["proto"] == L.PROTO_VERSION
    assert hello["caps"]["list_max"] == L.DEFAULT_LIST_MAX and hello["auth"] == "secret"
    assert "session" not in hello
    dev.handle({"t": "welcome", "proto": 1, "brain": "b", "session": "s-9"})
    assert dev.connected and dev.session == "s-9"
    dev.disconnect()
    dev.start()
    assert out[-1]["session"] == "s-9"


def test_list_navigation_and_select(h: Harness):
    h.dev.handle(LIST)
    h.dev.press("down")
    h.dev.press("down")
    h.dev.press("down")                      # wraps
    assert h.dev.screen.sel == 0
    h.dev.press("up")
    assert h.dev.screen.sel == 2
    assert h.events("ev.key") == []          # up/down consumed locally
    h.dev.press("select")
    assert h.events("ev.select") == [{"t": "ev.select", "sid": 4, "idx": 2, "id": "b"}]
    h.dev.press("back")
    assert h.events("ev.key")[-1] == {"t": "ev.key", "sid": 4, "key": "back"}


def test_tap_on_row_selects_and_elsewhere_taps(h: Harness):
    h.dev.handle(LIST)
    h.dev.tap(50, 16 + 24 + 3)               # second row
    assert h.events("ev.select")[-1]["idx"] == 1
    h.dev.tap(50, 5)                         # header area
    assert h.events("ev.tap")[-1] == {"t": "ev.tap", "sid": 4, "x": 50, "y": 5}


def test_stale_sid_updates_are_ignored_silently(h: Harness):
    h.dev.handle(LIST)
    h.dev.handle({"t": "list.sel", "sid": 99, "idx": 2})
    assert h.dev.screen.sel == 0 and h.dev.stale_updates == 1 and h.events() == []
    h.dev.handle({"t": "list.sel", "sid": 4, "idx": 2})
    assert h.dev.screen.sel == 2
    h.dev.handle({"t": "list.item", "sid": 4, "idx": 1, "value": "x"})
    assert h.dev.screen.items[1]["value"] == "x"


def test_text_append_follow_and_trim(clock: FakeClock):
    h = Harness(clock, caps={"text_cap": 100}, rows_visible=4)
    h.connect()
    h.dev.handle(TEXT)
    for i in range(10):
        h.dev.handle({"t": "text.append", "sid": 5, "text": f"line {i}\n"})
    assert h.dev.screen.scroll_line > 0                  # follows the tail
    h.dev.press("up")
    assert not h.dev.screen.follow_active
    top_before = h.dev.screen.scroll_line
    h.dev.handle({"t": "text.append", "sid": 5, "text": "more\n"})
    assert h.dev.screen.scroll_line == top_before        # stays where the user scrolled
    h.dev.handle({"t": "text.append", "sid": 5, "text": "z" * 60 + "\n"})
    assert len(h.dev.screen.body) <= 100
    assert not h.dev.screen.body.startswith("line 0")   # dropped from the front
    h.dev.handle({"t": "text.body", "sid": 5, "body": "fresh\n"})
    assert h.dev.screen.follow_active                    # re-sticks on text.body
    assert h.events("ev.key") == []


def test_popup_focus_results_and_toast_timeout(h: Harness):
    h.dev.handle(LIST)
    h.dev.handle({"t": "popup.show", "pid": 7, "text": "Stop?", "kind": "confirm", "ok": "Save", "cancel": "Keep"})
    h.dev.press("down")                      # input goes to the popup only
    h.dev.press("select")
    assert h.events() == [{"t": "ev.popup", "pid": 7, "result": "cancel"}]
    assert h.dev.popup is None
    h.dev.handle({"t": "popup.show", "pid": 8, "text": "Sure?", "kind": "confirm"})
    h.dev.press("back")
    assert h.events("ev.popup")[-1] == {"t": "ev.popup", "pid": 8, "result": "back"}
    h.dev.handle({"t": "popup.show", "pid": 9, "text": "Saved", "kind": "toast", "timeout_ms": 500})
    h.advance(600)
    assert h.events("ev.popup")[-1] == {"t": "ev.popup", "pid": 9, "result": "timeout"}
    h.dev.handle({"t": "popup.show", "pid": 10, "text": "Later", "kind": "toast", "timeout_ms": 5000})
    h.dev.handle({"t": "popup.hide", "pid": 10})
    assert h.dev.popup is None


def test_ptt_hold_short_press_is_select_and_hold_is_ptt(h: Harness):
    h.dev.handle(TEXT)
    h.dev.select_down()
    h.advance(50)
    h.dev.select_up()
    assert h.events() == [{"t": "ev.key", "sid": 5, "key": "select"}]
    h.out.clear()
    h.dev.select_down()
    h.advance(200)
    assert h.events("ev.ptt") == [{"t": "ev.ptt", "sid": 5, "state": "start", "stream": 1}]
    h.dev.mic_frame(b"\0\0" * 320)
    frames = h.audio()
    assert len(frames) == 1
    header, payload = A.unpack_audio(frames[0])
    assert header.stream == 1 and header.fmt == A.FMT_PCM16 and len(payload) == 640
    h.dev.select_up()
    assert h.events("ev.ptt")[-1] == {"t": "ev.ptt", "sid": 5, "state": "stop", "stream": 1}
    h.dev.mic_frame(b"\0\0" * 320)
    assert len(h.audio()) == 1                           # nothing sent after stop
    h.dev.select_down()
    h.advance(200)
    assert h.events("ev.ptt")[-1]["stream"] == 2         # next device stream id


def test_ptt_toggle_and_brain_mic(h: Harness):
    h.dev.handle({**TEXT, "ptt": "toggle"})
    h.dev.press("select")
    assert h.events("ev.ptt")[-1]["state"] == "start"
    h.dev.press("select")
    assert h.events("ev.ptt")[-1]["state"] == "stop"
    h.dev.handle({"t": "mic.start", "stream": 130, "fmt": "adpcm"})
    h.dev.mic_frame(b"\0\0" * 320)
    header, payload = A.unpack_audio(h.audio()[-1])
    assert header.stream == 130 and header.fmt == A.FMT_ADPCM and len(payload) == 164
    h.dev.handle({"t": "mic.stop", "stream": 130})
    assert h.dev.capture is None


def test_playback_reports_underrun_done_and_stop(h: Harness):
    h.dev.handle({"t": "audio.play", "stream": 128, "fmt": "pcm16", "rate": 16000, "preroll_ms": 200})
    chunk = A.pack_audio(A.FMT_PCM16, 128, 0, b"\0" * 1280)    # 40 ms
    h.dev.handle_audio(A.pack_audio(A.FMT_PCM16, 129, 0, b"\0" * 1280))   # wrong stream
    assert h.dev.dropped_audio == 1
    for _ in range(10):                                           # 400 ms buffered
        h.dev.handle_audio(chunk)
    h.advance(10)
    assert h.dev.play.started
    h.advance(300)
    playing = h.events("ev.audio")
    assert playing and playing[-1]["state"] == "playing"
    assert 0 < playing[-1]["played_ms"] <= 310 and playing[-1]["buffered_ms"] > 0
    h.advance(300)                                                # buffer runs dry
    assert [e["state"] for e in h.events("ev.audio")].count("underrun") == 1
    h.dev.handle_audio(chunk)
    h.dev.handle({"t": "audio.end", "stream": 128})
    h.advance(200)
    assert h.events("ev.audio")[-1]["state"] == "done"
    assert h.dev.play is None
    h.dev.handle({"t": "audio.play", "stream": 129, "fmt": "pcm16"})
    h.dev.handle_audio(A.pack_audio(A.FMT_PCM16, 129, 0, b"\0" * 1280))
    h.dev.handle({"t": "audio.stop"})
    assert h.events("ev.audio")[-1] == {"t": "ev.audio", "stream": 129, "state": "stopped",
                                        "played_ms": 0, "buffered_ms": 0}


def test_playback_starts_after_fallback_delay_without_preroll(h: Harness):
    h.dev.handle({"t": "audio.play", "stream": 128, "fmt": "pcm16", "preroll_ms": 1000})
    h.dev.handle_audio(A.pack_audio(A.FMT_PCM16, 128, 0, b"\0" * 1280))
    h.advance(100)
    assert not h.dev.play.started
    h.advance(100)
    assert h.dev.play.started


def test_recording_screen_lines_and_elapsed(clock: FakeClock):
    h = Harness(clock, caps={"rec_lines": 2})
    h.connect()
    h.dev.handle({"t": "screen.show", "sid": 9, "type": "recording", "state": "recording", "elapsed_ms": 1000})
    h.advance(500)
    assert h.dev.elapsed_ms() == 1500
    for i in range(3):
        h.dev.handle({"t": "rec.line", "sid": 9, "text": f"l{i}"})
    assert h.dev.screen.lines == ["l1", "l2"]
    h.dev.handle({"t": "rec.line", "sid": 9, "text": "l2 fixed", "replace": True})
    assert h.dev.screen.lines == ["l1", "l2 fixed"]
    h.dev.handle({"t": "rec.state", "sid": 9, "state": "processing", "hint": "Finishing"})
    h.advance(500)
    assert h.dev.elapsed_ms() == 1500                     # paused while processing
    h.dev.press("up")
    assert h.events("ev.key") == []
    h.dev.press("select")
    assert h.events("ev.key")[-1]["key"] == "select"


def test_settings_set_is_applied_and_echoed(h: Harness):
    h.dev.handle({"t": "settings.set", "volume": 55, "brightness": 80})
    assert h.dev.settings["volume"] == 55
    assert h.events("ev.settings") == [{"t": "ev.settings", "volume": 55}]   # unchanged values not echoed
    h.dev.set_setting(input_mode="buttons")
    assert h.events("ev.settings")[-1] == {"t": "ev.settings", "input_mode": "buttons"}


def test_ping_pong_and_keepalive(h: Harness):
    h.dev.handle({"t": "ping", "ts": 5})
    assert h.events("pong") == [{"t": "pong", "ts": 5}]
    h.out.clear()
    h.advance(10_000)
    assert h.events("ping"), "device pings after keepalive_s of silence"
    assert h.dev.connected
    h.advance(25_000)
    assert not h.dev.connected and h.dev.closed_reason == "keepalive"


def test_too_big_and_bad_json_text_frames(h: Harness):
    h.dev.handle_text("{" + '"t":"text.body","sid":1,"body":"' + "x" * 3000 + '"}')
    assert h.events("error")[-1]["code"] == "too_big"
    h.dev.handle_text("nope")
    assert h.events("error")[-1]["code"] == "bad_json"
    h.dev.handle({"t": "whatever.new", "x": 1})
    assert h.dev.unknown_types == 1 and len(h.events("error")) == 2


def test_disconnect_clears_everything(h: Harness):
    h.dev.handle(LIST)
    h.dev.handle({"t": "popup.show", "pid": 1, "text": "hi"})
    h.dev.handle({"t": "audio.play", "stream": 128})
    h.dev.disconnect()
    assert h.dev.screen is None and h.dev.popup is None and h.dev.play is None and not h.dev.connected
