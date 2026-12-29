# Pocket voice-app device

A pocket device for interactive voice apps. The hardware is a Waveshare
ESP32-S3-Touch-AMOLED-1.8 (1.8 inch AMOLED, two buttons, touch, microphone,
speaker). The device itself is deliberately dumb: it draws screens that a
**brain** describes, forwards button, touch and push-to-talk events, streams
microphone audio out and plays speech back. All apps live on the brain.

Two brains are planned. The first is a Python program on a computer, reached
over Wi-Fi. The second is an Android app, reached over Bluetooth Low Energy,
so the device works away from home. Both speak the same protocol; the device
never knows which one it is talking to.

First apps: talk to a language model (push-to-talk question, streamed spoken
answer) and meeting notes (live transcript, summary, action items). Small apps
such as a pomodoro timer come later and need no firmware change.

## Layout

```
docs/HARDWARE_NOTES.md   everything the hardware taught us; read it first
docs/PROTOCOL.md         the device-brain protocol (v1)
firmware/                C++ firmware on ESP-IDF 5.5 (no LVGL)
brain/                   Python brain, device simulator, tests
android/                 Android brain over BLE (later)
```

## Status

The first implementation of this project (an LVGL firmware with a different
app model) was replaced in December 2026; it survives in the git history and
in `docs/HARDWARE_NOTES.md`. The new implementation is being built milestone
by milestone; see `CLAUDE.md` for the milestone list and the current state.

## Quick start

Brain (Python 3.11+):

```bash
cd brain
python -m venv .venv && .venv/Scripts/activate   # or source .venv/bin/activate
pip install -e ".[dev]"
pytest -q                                         # offline, fakes only
pocket-brain serve                                # reads .env; see .env.example
pocket-brain serve -v                             # debug logging for the brain's own loggers (no frame dumps)
pocket-brain serve --trace-frames                 # also logs every WebSocket frame; shows hello.auth and transcripts
pocket-sim ws://localhost:8765                    # a simulated device in a window
pocket-sim ws://localhost:8765 --tui --script run.txt   # headless, scripted (see pocket_sim/__main__.py)
python -m tests.conformance.runner ws://localhost:8765  # protocol checks against a running brain
python tools/turn_timeline.py --wav question.wav        # one voice turn against a running brain, with latency marks (or --say "text")
python tools/device_check.py --sim                      # the device acceptance checker (self-test on the simulator)
python tools/device_check.py                            # the same against a real device that connects to it
python tools/soak.py --minutes 20 --devices 3 --storm 15 --latency 80 --jitter 30 --rate-kbps 120
                                                        # robustness soak: in-process brain, simulated devices on a
                                                        # BLE-like link, reconnect storm, leak table; --real uses whisper + piper
```

Adding an app is one Python file on the brain: see `docs/ADDING_AN_APP.md`.

Firmware (ESP-IDF 5.5 exported in the shell):

```bash
cd firmware
idf.py set-target esp32s3
idf.py build
idf.py --port COM6 flash monitor
```

The firmware's Wi-Fi credentials and brain address are set over the USB
console (`wifi set <ssid> <password>`, `brain set ws://host:8765`, then
`reboot`) and stored in flash. The device and the brain must be on a network
that lets clients talk to each other (a laptop hotspot does; many shared
networks do not). `firmware/tools/check_operator.py` runs the brain's
acceptance checker against the board unattended.

Bluetooth instead of Wi-Fi: `transport ble` on the console and `reboot`.
The device then advertises as its name (`pocket`), shows a 6-digit passkey
when a phone or computer pairs with it, and talks the same protocol over
GATT. On this computer the brain reaches it with the bleak bridge:

```bash
cd brain
pip install -e ".[ble]"                     # once
python tools/ble_bridge.py --name pocket -v  # pair from Windows Bluetooth settings first, typing the passkey
python tools/device_check.py --ble --ble-name pocket   # the acceptance checker as a BLE central
```

`transport ws` switches back. `ble status|bonds|forget <addr>|all|adv on|off`
on the console inspects and resets the Bluetooth side. On Windows,
`firmware/tools/m5_ble_check.py COM6 log.txt` (run with the brain's venv)
does the whole Bluetooth acceptance unattended: it switches the device to
BLE, pairs through WinRT typing the passkey it reads from the device's
console, runs the checker over BLE and switches back. `voice_turns.py`
works over either link.

## Settings

The brain reads `brain/.env` (see `brain/.env.example`); every value can also
be an environment variable.

| Setting | Values | Notes |
| --- | --- | --- |
| `LLM_PROVIDER` | `echo`, `openai_compat`, `agent_sdk`, `none` | `echo` repeats what you said (no model needed) |
| `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY` | | `openai_compat` talks to any `/v1/chat/completions` server; the default base URL is a local Ollama, which needs no key |
| `STT_PROVIDER` | `local`, `scripted`, `none` | `local` runs faster-whisper on this machine (`WHISPER_MODEL`, default `base`; `WHISPER_DEVICE`, default `cpu`); `scripted` transcribes every capture to `SCRIPTED_TEXT`, for offline development and the soak |
| `TTS_PROVIDER` | `piper`, `silence`, `none` | `piper` needs `PIPER_BIN` (the piper executable) and `PIPER_MODEL` (a `.onnx` voice with its `.json` beside it); `silence` plays silent audio of a plausible length |
| `SESSION_KEEP_S` | seconds, default `600` | how long a disconnected session (open apps, screens, conversation) waits for a resume before it is torn down |
| `TURN_LOG` | `1`, `0` | one line per voice turn on logger `pocket_brain.turns`: transcript, first model delta, first audio and audio done, in ms after push-to-talk release, plus underruns |
| `NOTES_DIR` | path | where meeting notes are written as markdown |
| `NOTES_PARTIAL_S`, `NOTES_MAX_S` | seconds | partial-save period while recording, and the longest recording |
| `AUTH_TOKEN` | string | shared secret; a device whose `hello.auth` does not match is refused with `bye auth`. Optional on `127.0.0.1` (simulator only); set it whenever `HOST` is reachable from the network, since any client that reaches the port can otherwise drive the brain, use its model login and read `NOTES_DIR`. The brain logs a warning when it is empty on a non-loopback `HOST` |
| `AUDIO_AHEAD_MS` | ms, default `2500` | cap on the speaker send-ahead, which the brain derives from the device's `play_buf_ms` (`docs/PROTOCOL.md` section 6); this setting only lowers it |
| `HOST`, `PORT` | | the WebSocket listen address (default `0.0.0.0:8765`) |

Model access: this project uses no Anthropic API key by the owner's choice.
`agent_sdk` drives Claude through the Claude Agent SDK, which uses the Claude
Code sign-in on this machine; the SDK documentation says third-party products
may not offer that login without approval, so treat it as a personal-use
option (details in `docs/HARDWARE_NOTES.md`). `openai_compat` with a local
Ollama model needs no account at all.
