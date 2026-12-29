# Adding an app

An app is one Python class on the brain. It never touches the device, the
link or the protocol: it shows screens through its `AppContext`, gets input
events and microphone audio back, and the device renders whatever it
declares. Nothing in the firmware changes when you add an app. The pomodoro
timer (`brain/pocket_brain/apps/pomodoro.py`, about 110 lines) is the worked
example below.

## 1. The class

```python
from ..screens import Item, ListScreen, MeterScreen
from .base import App, register

@register
class PomodoroApp(App):
    id = "pomodoro"                 # launcher row id and log name
    title = "Pomodoro"              # launcher label
    description = "Focus timer with breaks"

    async def on_start(self) -> None:
        items = [Item(id=f"preset{i}", label=label, value="min", data=(f, b))
                 for i, (label, f, b) in enumerate(PRESETS)]
        self.menu = ListScreen(self.title, items, on_select=self._pick)
        await self.ctx.show(self.menu)
        await self.ctx.status(text="Pomodoro")
```

`@register` adds the class to the launcher in import order; import the
module in `pocket_brain/apps/__init__.py` (`from . import chat, notes,
pomodoro, echo, settings`) and it appears as a row.

Lifecycle hooks, all `async`, all optional except `on_start`:

| Hook | When |
| --- | --- |
| `on_start()` | After the launcher opened the app. Must show a screen. |
| `on_resume()` | A screen above was popped, a child app closed, or the link came back and the top screen was re-shown. |
| `on_stop()` | The app's last screen was popped or it was closed. Tasks from `ctx.spawn` are cancelled right after. |
| `on_event(ev)` | Fallback for events on a screen that has no callback for them. |
| `on_audio(frame)` | Microphone frames of a capture this app owns (`frame.stream`, `frame.pcm` at 16 kHz). Push-to-talk frames come through the worker, in order between the `ev.ptt` start and stop callbacks. Frames of a `mic_start` capture are delivered as they arrive, even while another callback of this app is awaiting (a popup, for example): be ready before calling `mic_start` and keep this hook non-blocking (feed a stream; no network awaits). |
| `on_link_down()` | The device disconnected; tasks spawned with `tag="link"` are cancelled afterwards. |
| `on_device_change(device)` | Settings or battery changed (`device.settings`, `device.battery`). |

Every hook and every screen callback runs on the app's own worker, one at
a time, off the link pump. That is why a callback may simply `await
self.ctx.popup(...)` and continue with the answer. Anything that should
keep running while the user does other things goes into `ctx.spawn`.

## 2. What `AppContext` gives you

| Member | Purpose |
| --- | --- |
| `show(screen, replace=False)` | Push a screen (or replace the app's top one). Returns the screen. |
| `pop()` | Pop the top screen; popping the app's last screen closes the app. |
| `popup(text, ok="OK", cancel="Cancel", timeout_ms=None)` | Confirm dialog. Returns `"ok"`, `"cancel"`, `"back"` or `"timeout"`. Input is blocked until answered. |
| `toast(text, timeout_ms=1500)` | Short message; never covers an open question. |
| `status(text=None, busy=None)` | Status-bar app name and spinner. |
| `open(app_id)`, `close()` | Open another app on top; close this one. |
| `speaker` | `say(text)`, `say_stream(sentences)`, `play_pcm(pcm)`, `stop()`, `wait_done()`, `playing`, `spoken`. |
| `mic_start(fmt=None, max_s=None) -> stream`, `mic_stop()` | Capture outside push-to-talk (the notes app records this way). Frames beyond `max_s` seconds of audio (default 3600) are dropped; the capture itself stays open until `mic_stop` or a disconnect. |
| `set_device_settings(brightness=..., volume=..., input_mode=...)` | Ask the device to change a setting; it echoes the result through `on_device_change`. Values are clamped to the device first (`brightness`/`volume` 0..100, an `input_mode` the device cannot run becomes `both`), as the firmware would. |
| `device` | `DeviceInfo`: `settings`, `battery`, `input_mode`, `available_input_modes` (from `caps.input`: no `touch` without a touch controller), `has_touch`, `ptt_hint()`, `text_cap`, `list_max`, `rec_lines`. |
| `services` | `stt`, `tts`, `llm`, `notes`, `settings`, `clock`. |
| `clock` | `monotonic()`, `now_ms()`, `await sleep(seconds)`. Always use this clock so tests can run on virtual time. |
| `spawn(coro, tag=None)` | Background task tied to the app; cancelled on stop, or on link loss when `tag="link"`. An exception in it shows a toast and closes the app. |
| `connected`, `log` | Link state; a logger named after the app. |

## 3. Screens and their updates

Screens are plain objects. While a screen is the top one, its update
methods send patch messages; otherwise they only change the model and the
next `show` carries the full state. Strings are clipped to the protocol
limits and non-ASCII characters are mapped to fallbacks for you.

| Screen | Constructor | Updates |
| --- | --- | --- |
| `ListScreen(title, items, sel=0)` | `Item(id, label, value=None, data=None)`; pages itself to the device's `list_max` with More/Previous rows | `set_items(items, sel)`, `set_item(i, label, value)`, `set_sel(i)`, `selected_item()` |
| `TextScreen(title, body="", footer="", follow=True)` | streaming text; `ptt="hold"` or `"toggle"` enables push-to-talk on it | `append(text)`, `set_body(body)`, `set_footer(text)`, `set_title(text)` |
| `MeterScreen(title, label="", value=0, mode="progress", text="")` | `mode` is `progress` (bar, 0-100) or `level` (VU) | `set(value=, label=, text=)` |
| `RecordingScreen(title, state="recording", elapsed_ms=0, lines=[], hint="")` | the device times the elapsed counter and draws the level itself | `add_line(text, replace=False)`, `set_lines(lines)`, `set_state(state, hint)` |

Every constructor also takes callbacks: `on_select(screen, index, item)`,
`on_key(screen, key)`, `on_back(screen)`, `on_tap(screen, x, y)` and
`on_ptt(screen, state, stream)`.

The pomodoro meter:

```python
self.meter = MeterScreen(self.title, mode="progress", on_key=self._key)
...
await self.meter.set(value=100 * self.remaining // self.total, text=mmss(self.remaining))
```

## 4. How input reaches you

- `ev.select` on a list calls `on_select` with the absolute index and the
  `Item` (paging rows are handled before you see anything).
- `ev.key` carries `up`, `down`, `select`, `back` or `long`, but only the keys
  the device did not consume locally (lists and text pages scroll with
  up/down themselves). `back` goes to `on_back` if set; otherwise to
  `on_key(screen, "back")`, and if that returns `False` the session pops
  the screen for you. Return `True` to swallow a key.
- `ev.tap` goes to `on_tap`; taps on list rows arrive as selects.
- `ev.ptt` (`"start"`/`"stop"` with the device's stream id) goes to
  `on_ptt` on screens created with `ptt="hold"` or `"toggle"`; the
  microphone frames follow in `on_audio` and the session owns the capture
  for you.
- A popup blocks all other input until the device answers it.

The pomodoro key handler shows the pattern of asking before leaving:

```python
async def _key(self, screen: MeterScreen, key: str) -> bool:
    if key == "select":
        self.running = not self.running
        await screen.set(label=self._label())
        return True
    if key == "back":
        if not self.running:
            await self._leave()          # pops the meter, back to the presets
            return True
        if await self.ctx.popup("Leave the running timer?", ok="Leave", cancel="Stay") == "ok":
            await self._leave()
        return True
    return False
```

## 5. Time, audio, settings

Tick with the context clock inside a spawned task; never `asyncio.sleep`:

```python
async def _tick(self) -> None:
    while self.meter is not None:
        await self.ctx.clock.sleep(1)
        ...
        await self.ctx.toast("Time's up")
        await self.ctx.speaker.say("Time's up. Take a break.")
```

`speaker.say` returns once the audio was handed to the device (or `None`
when there is no synthesiser; the sentence still lands in
`speaker.spoken`). For streamed replies use `say_stream` with an async
iterator of sentences, as the chat app does. Read device settings from
`ctx.device.settings` (`brightness`, `volume`, `input_mode`) and use
`ctx.device.ptt_hint()` for footer text that matches the input mode.

## 6. Testing with the harness

`tests/conftest.py` provides `harness` (fake link, fake clock, Null speech,
Echo model) and `vharness` (fake STT/TTS/LLM and a notes store). A test
drives the brain exactly like a device would:

```python
@pytest.mark.asyncio
async def test_select_pauses_and_resumes(harness):
    await harness.connect()
    await harness.select_app("pomodoro")
    await harness.select_app("preset0")        # any row id on the current screen
    await harness.key("select")
    assert harness.link.last("meter.set")["label"] == "Focus (paused)"
```

Advance virtual time with `harness.clock.advance(ms)` followed by
`await settle()`; during long waits send a device `ping` every 10 s or
the keepalive watchdog will close the link. Answer popups with
`await harness.send({"t": "ev.popup", "pid": pid, "result": "ok"})`.
Inspect what the brain sent with `harness.link.last(type)` and
`harness.link.of_type(type)`. Keep tests offline; the whole suite must
stay under 30 s.

## 7. Try it in the simulator

```bash
cd brain
.venv/Scripts/python -m pocket_brain.main serve --host 127.0.0.1 --port 8765 -v
.venv/Scripts/python -m pocket_sim ws://127.0.0.1:8765
```

Pick the app in the launcher window with the arrow keys and Enter;
Backspace is back, L is a long press, holding Space is push-to-talk.
