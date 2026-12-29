# Pocket voice-app device: notes for Claude Code

A dumb device (Waveshare ESP32-S3-Touch-AMOLED-1.8) that renders screens
declared by a brain, forwards input, and streams audio both ways. Apps live
on the brain. Read `docs/HARDWARE_NOTES.md` before touching the firmware and
`docs/PROTOCOL.md` before touching either side of the link.

## Layout

```
firmware/   C++ (gnu++20, no exceptions/RTTI) on ESP-IDF 5.5.5, no LVGL
            main/, components/{core, screen_model, protocol (codec, audio header,
            BLE framing), ui_mono, link (WsLink + BleLink behind one Link), audio,
            board, display, input, power, settings, session, diag},
            host/ (plain CMake + doctest build of the IDF-free components)
brain/      Python 3.11+ package pocket_brain/ (protocol, transport, screens, session,
            audio_out, apps, services, util), pocket_sim/ (device simulator), tests/, tools/
docs/       HARDWARE_NOTES.md (facts), PROTOCOL.md (the contract)
android/    later: Kotlin brain over BLE
```

## Commands

Firmware (needs ESP-IDF exported; on the dev laptop use
`C:\esp\work\idf.ps1 <idf.py args>`, which exports and builds in
`C:\esp\build\pocket`):

```bash
cd firmware
idf.py set-target esp32s3        # once
idf.py build                     # must finish with no warnings from firmware/components or main
idf.py --port COM6 flash         # the port moves; the board is VID 303A PID 1001
idf.py size                      # check internal RAM after memory-related changes
python tools/gen_font.py <bdf> <out.cpp> <name>   # regenerate a spleen font table
```

Host build of the IDF-free components (screen model, navigator, canvas,
renderer, fonts, ADPCM codec, protocol codec, session core) with doctest.
cJSON comes from the ESP-IDF tree (`CJSON_DIR`, default `$IDF_PATH/components/json/cJSON`). Golden frames live in
`firmware/host/tests/golden/*.pbm`; they are written on the first run or
with `POCKET_UPDATE_GOLDENS=1`, and a failing golden leaves a `.actual.pbm`
next to it. `python tools/fb2png.py a.pbm a.png --scale 3` makes either
viewable. The ADPCM vectors in `firmware/host/tests/vectors/` come from the
brain's reference codec: `python firmware/tools/gen_adpcm_vectors.py` with the
brain venv active. On the dev laptop the toolchain is the portable MinGW GCC:

```bash
cd firmware
cmake -S host -B C:/esp/build/pocket-host -G Ninja \
  -DCMAKE_C_COMPILER=C:/esp/mingw64/bin/gcc.exe -DCMAKE_CXX_COMPILER=C:/esp/mingw64/bin/g++.exe \
  -DCMAKE_MAKE_PROGRAM=C:/esp/tools/tools/ninja/1.12.1/ninja.exe
cmake --build C:/esp/build/pocket-host && (cd host && C:/esp/build/pocket-host/tests.exe)
```

Device console (USB, 115200): `wifi set <ssid> <password>` and `brain set
ws://host:8765` store the link settings (quote an SSID with spaces; reboot
afterwards), `wifi status|scan`, `link [stats|connect|disconnect|reconnect]`,
`session [dump|settings|refresh]` show and drive the link and the protocol
session, `key up|down|select|back|long|settings|tap x y` injects an input
event (what `firmware/tools/check_operator.py` uses to answer the acceptance
checker's prompts), `ui demo <n>` shows local demo screen n
(0 launcher, 1 chat, 2 notes, 3 meter, 4 recording, 5 confirm, 6 toast,
7 long labels, 8 settings, 9 about; `ui demo -1` returns to the session),
`ui stress [s]` runs a scripted workload and prints frame times and per-task
CPU, `ui stats` prints the counters, `pattern <n>` shows a test pattern
(`pattern -1` or a PWR hold cycle returns to the UI). Audio: `tone <hz> [ms] [amp%]` plays a sine,
`loopback on|adpcm|off` sends the microphone to the speaker (lower `vol`
first, the microphone hears the speaker), `level [on|off]` prints the
microphone level (`on` keeps feeding the UI meter), `vol <0-100>` and
`gain <0-42>` set and save speaker volume and microphone gain, `audio`
prints capture and playback counters and `audio suspend|resume` closes and
reopens the codec. Power: `power status|dump` print the state, battery,
boot history and (dump) the PM locks and AXP2101 registers, `power
dim|off|wake` force the screen states, `power timers <dim_s> <off_s>
<sleep_min>` saves the policy timers, `power sleep now [s]` deep-sleeps
(optional timer wake; the USB console drops until the wake reboot),
`power poweroff` turns the PMU off (press PWR to start again),
`power usb-ignore on|off [wake_s]` makes the policy treat USB as absent
for bench tests, `power lightsleep on|off` toggles light sleep, `power
lowpower test [s] [nosleep]` runs the battery-only low-power mode for a
few seconds and then restarts the chip (the console does not survive it),
`power charger [apply [cc_ma]]` shows or writes the charger settings.
`brain auth <token>|clear` stores the `hello.auth` secret.
`firmware/tools/m4_power_check.py` runs the power acceptance unattended;
`firmware/tools/m5_ble_check.py` (brain venv, Windows) runs the Bluetooth
one: BLE mode, WinRT passkey pairing typed from the console log,
`device_check.py --ble`, back to Wi-Fi. `voice_turns.py` works over
either link (`--link-pattern`).
Bluetooth: `transport ws|ble` picks the link for the next boot (saved),
`ble status` prints state, peer, MTU, RSSI, bonds and the passkey while
pairing, `ble bonds`, `ble forget <addr>|all` and `ble adv on|off` manage
the bonds and advertising; `link stats` shows fragment counts and buffer
waits on BLE. The laptop side is `python tools/ble_bridge.py --name pocket -v`
in `brain/` (bleak; pair from Windows Bluetooth settings first with the
passkey on the screen).

Brain:

```bash
cd brain
python -m venv .venv && .venv/Scripts/activate
pip install -e ".[dev]"          # add [stt], [agent], [openai], [sim-audio] extras as needed
pytest -q                        # offline, fakes only, under 30 s
pocket-brain serve               # reads .env; see .env.example
pocket-sim ws://localhost:8765   # simulated device window; --tui, --script, --wav, --mtu/--rate-kbps for BLE
python -m tests.conformance.runner ws://localhost:8765   # 9 protocol checks against a running brain
python tools/turn_timeline.py --wav q.wav    # one voice turn with latency marks, against a running brain (or --say)
python tools/device_check.py --sim           # device acceptance checker, self-test on the simulator
python tools/device_check.py                 # the same, waiting for a real device to connect
# unattended against the board (the ESP-IDF python has pyserial; the brain venv runs the checker):
C:/esp/tools/python_env/idf5.5_py3.11_env/Scripts/python.exe ../firmware/tools/check_operator.py COM6 C:/esp/work/check.log --python .venv/Scripts/python.exe
python tools/soak.py --minutes 20 --devices 3 --storm 15 --latency 80 --jitter 30 --rate-kbps 120
                                             # robustness soak (offline: echo LLM, scripted STT, silence TTS); exit 1 on growth or errors
```

New apps: one file under `brain/pocket_brain/apps/`, see `docs/ADDING_AN_APP.md`.

Do not commit `firmware/build/`, `firmware/managed_components/`,
`firmware/sdkconfig`, `brain/.env`, or `brain/notes/`.

## Milestones

M0 board/display/input + protocol package and DeviceModel; M0.5 MonoRenderer
+ brain session/launcher/simulator; M1 audio loopback; M2 link + screens;
M3 voice turns (chat, notes); M4 power; M5 BLE; M6 pomodoro + Android spike.
Each firmware milestone has a hardware acceptance test; keep boot logs under
`C:\esp\work` on the dev laptop.

State (2026-12-28): firmware M0, M0.5, M1, M2 and M3 accepted on the board.
M2 = `components/protocol` (cJSON codec, hello/events, audio header),
`components/link` (Wi-Fi station, WebSocket client with our own transport
for TCP_NODELAY, control and audio tx rings, backoff 1/2/4/8/15 s),
`components/session` (IDF-free `SessionCore` mirroring the brain's
DeviceModel plus the task glue; local boot/provisioning/disconnected/settings
screens at sids 0xF000+). `brain/tools/device_check.py` passes 14/14 against the board over
the laptop hotspot (reconnect with session resume in 1.1 s, 2 s playback
with 0 underruns, 44 microphone frames per second window, toast timeout
1.53 s); `pocket-brain serve` drives the launcher. Brain M0, M0.5, M3, M4
soak, and the brain halves of M5 and M6 are done (356 offline tests, about
15 s; `tools/device_check.py --ble` runs the checker as a BLE central).

Firmware M3 accepted on the board the same day with
`firmware/tools/voice_turns.py` and `notes_recording.py` (laptop speakers
into the device microphone, whisper base + piper + echo LLM over the hotspot):
10/10 push-to-talk turns, 0 underruns, 0 dropped microphone frames,
device-added playback latency 11 to 61 ms (`session dump` prints a `turn:`
line with the marks); an interrupting PTT flushes playback and reports
`stopped` within 43 ms; a 67 s Notes recording streamed 3334 frames with
live transcript lines and a saved note. The hotspot stalls for 1 to 2 s now
and then (the laptop radio also serves a 5 GHz station), so the link keeps
control messages in their own ring ahead of audio, sends `ev.ptt stop`
behind the queued frames, buffers 2 s of microphone audio and 4 s of
playback, and rides out 4 s socket stalls.

Firmware M4 (power) accepted on the board (2026-12-28, 22:39, on USB):
`components/power` (AXP2101 driver, `PowerManager` with
Active/Dim/ScreenOff/deep sleep, `CONFIG_PM_ENABLE` with 240/80 MHz
scaling and light sleep, battery for the status bar, boot history in NVS,
session token in RTC memory for the resume after a deep sleep), the input
gate (the waking press is swallowed), the ui display on/off request, and
the protocol follow-ups (`hello.auth` from `brain auth`, `bye busy` holds
5 s, keepalive and `time` traffic no longer counts as activity).
`firmware/tools/m4_power_check.py` passed all six steps: boot, status,
forced states (display on 48 ms after the wake), timers (dim 4.8 s, off
9.8 s), a 10 min screen-off soak with the brain connected (0 keepalive
drops, heap 123767 to 123687) and the deep-sleep round trip (`power sleep
now 20`: clean close, session resumed 23 s later with the kept token, boot
history shows the timer wake). The battery-only low-power mode (80 MHz +
light sleep, `--policy` / `--lowpower`) is still unmeasured: the USB
console does not survive it, so it needs a battery or a replug per run.
Firmware M5 (BLE) accepted on the board the same evening (23:08):
`components/protocol/ble_framing` (fragmenter and reassembler checked
against the brain's `vectors/ble_framing.json`, 28 vectors),
`components/link` split into the abstract `Link`, the shared `TxQueue`
rings, `WsLink` and the NimBLE `BleLink` (service `b5a3f0a0-...`,
encrypted + authenticated access, passkey pairing, bonds in NVS, notify
pacing by host buffers, Battery and Device Information services), the
`transport` setting, the pairing screen (sid 0xF004) and BLE text on the
disconnected screen, the Bluetooth status glyph, and the console commands
above. `firmware/tools/m5_ble_check.py`: pairing with the typed passkey in
2.6 to 4.2 s, `device_check.py --ble` 14 of 14 at MTU 517 (adpcm
playback without underrun, `audio.stop` acknowledged in 94 ms, resume 1.2 s
after a drop), 5 of 5 voice turns through `brain/tools/ble_bridge.py`
with adpcm both ways and 0 underruns. What it took: the device initiates
no PHY or data-length procedure (the controller asserted or hung on HCI
when its procedure met the central's, see HARDWARE_NOTES), the fast
connection interval is requested after encryption until the link is up,
the brain's `BleLink` writes control ahead of queued audio (`audio.play`
and `audio.end` stay in the audio lane), takes the MTU from the device's
INFO (bleak can report 23), reuses the scanned device for reconnects, and
caps the BLE send-ahead at 1200 ms (`BLE_AHEAD_MS`). 87 host test cases
pass.
An adversarial review of the firmware (2026-12-28, night) confirmed 36
findings; all are fixed in the tree and the fixed build passed the M2/M3
checks again on the board (device checker 14/14, 10/10 voice turns,
interruption 2/2):
the ui task now builds its queue set before any producer and drains it
per the FreeRTOS contract, keeps a brain-set list selection on screen,
keeps a hold-mode push-to-talk and a pending popup across `screen.show`,
and defers a brain screen while the local settings are up; the audio
component serialises suspend/resume with the stream starts under one
mutex (a stream start reopens a parked codec itself), counts codec write
errors and tracks the DMA tail with a self-re-anchoring estimate; the
decoder bounds JSON nesting at 16 (also compiled into cJSON); deep sleep
clears the RTC timer esp_pm leaves armed and arms its own wake sources
last; the panel is driven by the ui task only (`bright`, `mask`, `safe`
and the pre-sleep SLPIN go through it, `present` survives a failed band);
every press restarts the power timers; a touchless unit never ends up in
touch-only input mode; `ev.battery` changes inside the minute are sent
when the minute is up; the WebSocket link stops its client before sleep
and retries a message that lost the client lock; the touch handle swap is
mutex-protected; the critical-battery power-off needs VBAT to agree with
the gauge. Firmware next: the battery-only low-power measurement, the
`long` key for buttons, INT-gated touch polling, and the Android brain
(M6 spike).
The brain mirrors the three rules that review pinned down: `limits.py`
has `MAX_JSON_DEPTH` 16 and `MAX_SESSION_TOKEN_CHARS` 64, enforced when
decoding (deeper text is `bad_json`, a longer token `bad_field`) and when
encoding (the brain never emits deeper JSON or a longer token); the
simulator drops a toasted `error` while a brain popup is pending; the
settings app cycles the input mode only through the modes in
`caps.input` and `settings.set` values are clamped to the device
(`DeviceInfo.clamp_settings`). `tests/test_fix_firmware_mirror.py` holds
the regression tests.

Firmware follow-ups the brain already supports (PROTOCOL.md has the rules):

- Map a button gesture to the `long` key (only touch has one) and gate the
  touch polling on the INT line (GPIO21).
- Done in M4: `hello.auth` from the stored token, `bye busy` as a 5 s hold
  with the session token kept, `time` accepted at any moment.

## Conventions

- The device never decides anything an app would decide. New behaviour goes
  on the brain; the firmware changes only for new screen types, inputs or
  hardware features.
- Protocol: JSON messages with a short `t` key, binary audio with a 4-byte
  header, hard size limits (JSON 2048 B, audio 1604 B). Screens are addressed
  by `sid`, popups by `pid`; events carry the sid; audio carries stream ids.
  Nothing above a transport may assume Wi-Fi or WebSocket.
- Firmware single-writer rules: only the `ui` task touches the framebuffers
  and the live screen model, only `link_tx` calls the transport, only
  `session` interprets messages. ISR to task only through FromISR gives.
  Big or growable buffers go in PSRAM; internal RAM is the scarce resource.
- Firmware errors are `Result<T>` values, never exceptions. IDF-free code
  (screen model, renderer, protocol codec, BLE framing, session core,
  ADPCM) must build on the host.
- Transports implement `brainlink::Link` and feed `brainlink::Sink`; the
  session only sees `LinkStatus`. A new transport adds a `Transport` value,
  a state enum and a local-screen text, nothing above that.
- Brain: apps subclass `App` and only use `AppContext`; services are
  protocols with fakes in `tests/conftest.py`; the model is behind the
  `LLM`/`Conversation` interface and chosen by `LLM_PROVIDER`. Tests stay
  offline.
- UI: MonoUI look (black, white one-bit graphics, pixel fonts, integer
  ease-out glides, XOR selection box) behind the `UiRenderer` interface, so
  the whole look can be swapped.

## Hardware gotchas (details in docs/HARDWARE_NOTES.md)

- Pulse expander pin EXIO2 low for 20 ms before probing the touch
  controller, every boot. Never call `i2c_master_bus_reset()`.
- PWR button is expander pin EXIO4 and also the PMU power key (6 s hold
  powers off): no long PWR holds in the UI. BOOT is GPIO0.
- The vendor board package is not used (it drags in LVGL); the panel and
  touch are driven through `esp_lcd_co5300` and `esp_lcd_touch_ft5x06`.
- Over BLE the device never starts a PHY or data-length procedure itself:
  the ESP32-S3 controller asserted (`llc_phy_upd.c 731`) or stopped
  answering HCI when its procedure collided with the central's. Request
  connection parameters only (the central runs that procedure).
- The radio is 2.4 GHz only. The console is USB-Serial-JTAG, and it does
  not survive the low-power mode (80 MHz + light sleep): releasing the PM
  locks while on the laptop's USB wedged the console until a replug. The
  power manager keeps full speed whenever VBUS is present; test low power
  only with `power lowpower test` (it restarts the chip) or on battery.
