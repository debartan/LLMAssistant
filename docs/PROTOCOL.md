# Device-brain protocol, version 1

The device renders screens the brain declares, reports input, and moves
audio. This document is the contract between the firmware, the Python brain
and the future Android brain. The JSON schemas in
`brain/pocket_brain/protocol/schema/` are the machine-readable form; this
file is the human one. Keep them in step.

## 1. Layers

```
app messages (JSON objects, UTF-8)   |   audio messages (binary, 4-byte header + samples)
--------------------------------------------------------------------------------------
message layer: one message is one unit; ordered and reliable within a direction
--------------------------------------------------------------------------------------
transport: WebSocket (text frame = one JSON message, binary frame = one audio message)
           BLE GATT (fragments with a small header, section 10)
```

Rules that keep the protocol transport-agnostic:

- No reliance on WebSocket ping/pong, close codes, subprotocols or
  compression. Keepalive is the message-level `ping`/`pong`.
- Each direction is an ordered stream. A receiver may assume message N was
  sent before message N+1 in the same direction. Across the two BLE
  characteristics ordering is not guaranteed; stream ids make that safe.
- Hard size limits (section 9) so the device can reassemble into fixed
  buffers.
- WebSocket specifics on the brain side: a connection that carries an HTTP
  `Origin` header is refused during the handshake (browsers always send
  one; devices, the simulator and the tools never do, so a web page cannot
  drive the brain), and the close handshake is bounded to 1 s, since the
  protocol does not rely on it.

## 2. Handshake

The device sends `hello` within 2 s of connecting. The brain answers
`welcome` (or `bye`), then immediately `status.set` and a `screen.show`.

```json
{"t":"hello","proto":1,"dev":"esp32s3-a1b2c3","fw":"0.1.0","model":"ws-amoled-1.8",
 "screen":{"w":184,"h":224,"cols":30,"rows":16},
 "caps":{"mic":["pcm16","adpcm"],"spk":["pcm16","adpcm"],"rate":16000,
         "play_buf_ms":4000,"max_msg":2048,"text_cap":8192,"rec_lines":6,"list_max":32,
         "input":["buttons","touch","ptt"],"routes":["device"],
         "screens":["list","text","popup","meter","recording"]},
 "settings":{"brightness":80,"volume":70,"input_mode":"both"},
 "battery":{"pct":-1,"charging":false,"usb":true},
 "session":"s-9f1c","auth":"optional-shared-secret"}
```

```json
{"t":"welcome","proto":1,"brain":"pocket-brain 0.1.0","session":"s-9f1c","resumed":true,
 "time":1798000000,"tz_offset_min":480,
 "audio":{"mic":"pcm16","spk":"pcm16","rate":16000,"chunk_ms":40,"preroll_ms":200,"ahead_ms":2500},
 "keepalive_s":10,"features":[]}
```

```json
{"t":"bye","reason":"proto","supported":[1]}
```

- `dev` is a stable id (MAC-derived): 1 to 64 characters from `A-Z a-z 0-9
  . _ : -`, since it keys the brain's session table and appears in its log.
  `fw` is 1 to 64 printable ASCII characters. Anything else is answered
  with `error bad_field` and the connection is closed. `session` is the
  token from the last `welcome`, or absent; it is 1 to 64 characters (the
  device keeps a copy in a fixed buffer for the resume after a deep sleep
  and does not keep a longer one); `resumed:true` means the brain kept the
  app state (section 8).
- The hello is a message like any other: over 2048 bytes it is answered
  with `error too_big` and the close (section 9). `caps.max_msg` must be at
  least 512 or the welcome could not be delivered; below that, `error
  bad_field` and the close.
- `screen.w/h` is the logical resolution the device renders; `cols/rows`
  the body-font character grid. The brain wraps and pages accordingly.
- `caps.mic`/`caps.spk` list the audio formats the device can send and
  receive; the brain picks one per direction from the intersection and
  states it in `welcome.audio`. `caps.routes` is `["device"]` or
  `["device","phone"]` (section 6).
- `caps.max_msg`, `text_cap`, `rec_lines`, `list_max` are device buffer
  sizes the brain must respect.
- `settings` and `battery` mirror the device state at connect time.
- `auth`: optional shared secret; a mismatch answers `bye {"reason":"auth"}`.
- `bye.reason`: `proto` (`supported` lists the brain's versions), `auth`,
  `busy`. `busy` is temporary: the brain already serves a live connection
  for this `dev` and the hello carried no, or a stale, `session` token (the
  brain pings the live link first and replaces it when nothing answers
  within 1.5 s, so a rebooted device is not refused), or the brain's
  session table is full of live sessions. The device keeps its token and
  retries with the backoff of section 8; it must not treat `busy` as a
  reason to forget the session.

## 3. Screens

The device holds exactly one current screen (`sid`) plus two overlays: the
status bar and at most one popup (`pid`). `screen.show` replaces the current
screen; update messages name the `sid`. The device silently ignores an
update or event whose `sid`/`pid` is not current; the brain's model stays
authoritative and resyncs with the next `screen.show`.

Common fields of `screen.show`: `sid` (1..65535, unique per connection),
`type`, `title` (≤ 24 chars), `ptt` (`hold`, `toggle`, `off`; default
`off`), `keys` (optional list of keys to forward even when the screen would
consume them locally).

### list

```json
{"t":"screen.show","sid":4,"type":"list","title":"Notes","sel":0,
 "items":[{"id":"new","label":"+ New recording"},
          {"id":"20261228-091500-standup","label":"Standup","value":"12-28"},
          {"id":"more","label":"More..."}]}
```

Updates: `list.items {sid, items, sel?}` (replace all), `list.item {sid,
idx, label?, value?}`, `list.sel {sid, idx}`. Device-local: up/down cursor
with wrap, scroll animation. Events: `ev.select {sid, idx, id}`; a tap on a
row is an `ev.select` for that row.

### text

```json
{"t":"screen.show","sid":5,"type":"text","title":"Chat","body":"",
 "footer":"Hold to talk","follow":true,"ptt":"hold"}
```

Updates: `text.append {sid, text}` (≤ 240 chars), `text.body {sid, body}`
(replace), `text.title {sid, title}`, `text.footer {sid, footer}`.
Device-local: up/down scroll; with `follow:true` the view sticks to the
bottom until the user scrolls up and re-sticks on `text.body`. Beyond
`text_cap` the device drops text from the front at a line boundary.

### popup (overlay)

```json
{"t":"popup.show","pid":7,"text":"Stop and save?","kind":"confirm","ok":"Save","cancel":"Keep going"}
{"t":"popup.show","pid":8,"text":"Saved","kind":"toast","timeout_ms":1500}
```

`popup.hide {pid}`. Device-local: cursor between ok and cancel. Events:
`ev.popup {pid, result}` with `ok`, `cancel`, `timeout`, `back`. While a
popup is up the device sends no other input events.

`timeout_ms` is optional on both kinds (0 to 600000): when it elapses the
device hides the popup and answers `ev.popup {result:"timeout"}`. The
device discards its popup with the link (section 8); the brain then drops
a pending toast, answers a pending question `back` on the device's behalf
so the app moves on (it may ask again from `on_resume`), and on resume
re-sends, under a fresh `pid`, a popup raised while the device was away,
unless its `timeout_ms` has already passed.

### meter

```json
{"t":"screen.show","sid":6,"type":"meter","title":"Pomodoro","label":"Focus",
 "value":62,"mode":"progress","text":"15:12"}
```

`meter.set {sid, value?, label?, text?}`. `mode` is `progress` (bar with
percent) or `level` (VU style). All keys are forwarded as `ev.key`.

### recording

```json
{"t":"screen.show","sid":9,"type":"recording","title":"Recording","state":"recording",
 "elapsed_ms":0,"lines":[],"hint":"press to stop"}
```

`rec.line {sid, text, replace?}` (append a transcript line, or replace the
last one when `replace:true`), `rec.state {sid, state, hint?}` with
`recording`, `paused`, `processing`, `done`, `rec.lines {sid, lines}`
(resync). Device-local: the elapsed timer counts from `elapsed_ms`; the
level bar comes from the device's own microphone level.

### status bar (overlay)

`status.set {text?, busy?}`: `text` ≤ 12 chars (the app name), `busy` shows
a spinner. Link state, clock (from `welcome.time` and the device clock) and
battery are device-local.

## 4. Input events (device to brain)

| Type | Fields | Notes |
| --- | --- | --- |
| `ev.select` | `sid, idx, id` | List row chosen (button or tap) |
| `ev.key` | `sid, key` | `up`, `down`, `select`, `back`, `long`; only keys the screen does not consume locally |
| `ev.tap` | `sid, x, y` | Logical pixel coordinates; not sent for list rows |
| `ev.ptt` | `sid, state, stream` | `start`/`stop`; the device starts and stops capture itself; `stream` is the mic stream id it chose (1..127). The brain matches `stop` by `stream`, not `sid`: it closes the capture it names even when the screen changed meanwhile, and routes it to the screen that took the `start` |
| `ev.popup` | `pid, result` | |
| `ev.audio` | `stream, state, played_ms, buffered_ms` | `playing` every 250 ms while playing, `done` when drained after `audio.end`, `stopped` after `audio.stop`, `underrun` once per underrun |
| `ev.settings` | `brightness?, volume?, input_mode?` | The local settings screen changed a value |
| `ev.battery` | `pct, charging, usb` | On a change of 5 % or more or a charger plug/unplug, at most once a minute; a change inside the minute is sent when the minute is up, not dropped |
| `ev.local` | `screen` | `"settings"` entered, `null` left; on `null` the brain re-sends `status.set` and a full `screen.show` (updates sent while the local screen was up were dropped) |
| `error` | `code, msg, ref?` | Section 7 |

Push-to-talk on the device: `hold` means the select button held for 150 ms
or more starts and release stops (a short press stays `select`); `toggle`
means select toggles; in touch mode a long press on the body does the same.
The brain never needs to know which gesture was used.

## 5. Microphone and speaker control (brain to device)

| Type | Fields |
| --- | --- |
| `mic.start` | `stream` (128..255), `fmt` |
| `mic.stop` | `stream` |
| `audio.play` | `stream` (128..255), `fmt`, `rate`, `preroll_ms` |
| `audio.end` | `stream`: the last frame was sent; the device reports `done` when drained |
| `audio.stop` | `stream?`: flush now (all streams if absent); the device reports `stopped` |

Stream ids chosen by the device are 1..127 (push-to-talk captures), by the
brain 128..255, both wrapping. The device drops speaker frames whose stream
is not the current `audio.play` stream. The brain drops microphone frames
whose stream is not an active capture, after a 100 ms grace period
following `ev.ptt stop` or `mic.stop` during which late frames are still
accepted. A push-to-talk capture is kept for at most 120 s of audio: frames
beyond that are dropped (the brain logs it once) while the stop and the
grace period still work. A brain-started capture has the limit its app
asked for, 1 h by default.

## 6. Audio message framing

```
byte 0   fmt     0x01 pcm16: 16-bit signed little-endian mono 16 kHz
                 0x02 adpcm: IMA ADPCM 4-bit mono 16 kHz, one block per message,
                             4-byte block header: int16 predictor, uint8 step index, 0
                 0x03 opus:  reserved (16 kHz mono, one packet per message)
byte 1   stream  stream id (section 5)
byte 2-3 seq     uint16 little-endian, per stream, wraps; for loss detection and logs
byte 4.. payload
```

Device to brain: 20 ms per message (pcm16: 640 + 4 bytes; adpcm: 160 + 4 +
4 bytes). Brain to device: `welcome.audio.chunk_ms` per message (40 ms
pcm16 on WebSocket = 1284 bytes; 20 ms adpcm on BLE = 168 bytes). Maximum
audio message: 1604 bytes (50 ms pcm16). Formats are negotiated per
direction in the handshake.

Audio routes: with route `device` the audio crosses the link as above.
With route `phone` (a phone brain using its own microphone and speaker) no
audio crosses the link; `ev.ptt` still marks the turn and the brain still
sends `audio.play`/`audio.end` without frames so the device can show the
speaking state.

Playback pacing (brain side): `welcome.audio.ahead_ms` follows the
device's speaker buffer, `min(2500, max(200, play_buf_ms - 1000))`, so a
4 s buffer gets 2500 ms and the 2 s fallback buffer 1000 ms; the brain's
`AUDIO_AHEAD_MS` setting can only lower it. The brain sends `preroll_ms +
ahead_ms` of audio at once, then stays `ahead_ms` ahead of the device's
play position, which the `ev.audio playing` reports correct; an `underrun`
report grows `ahead_ms` by half, capped at `play_buf_ms - 1000`. The
device's buffer therefore always holds `preroll_ms + ahead_ms + chunk_ms`
plus the link's jitter.

## 7. Errors

`{"t":"error","code":"too_big","msg":"2310 > 2048","ref":"screen.show","show":false}`
in either direction. Codes: `bad_json`, `too_big`, `unknown_type` (debug
only), `bad_field`, `no_screen` (update for a non-current sid; devices may
stay silent), `bad_audio`, `busy`, `app` (brain app exception; `show:true`
makes the device toast `msg`), `proto`, `auth`. The brain logs device
errors; the device shows brain errors only when `show:true`, and never
over a pending popup: a toasted error is dropped while a `popup.show` is
waiting for its answer, so the question stays on screen. The device
answers `too_big` as soon as the transport announces an oversize text
message, without buffering it; a `bad_field` reply carries the message type
in `ref` and the field in `msg`.

## 8. Keepalive, time, reconnection

- Either side sends `ping {ts}` (`ts` is the sender's millisecond clock,
  optional; `t` is taken by the type key); the peer answers `pong {ts}`
  echoing it. The device pings every `keepalive_s` of silence; any message
  resets the timer. A side that hears nothing for three periods closes the
  transport.
- `time {time, tz_offset_min}` is carried by `welcome` and sent again as a
  `time` message every 24 h and when the brain's timezone offset changes;
  the device applies it whenever it arrives.
- The device reconnects with backoff 1, 2, 4, 8, 15 s and sends `hello` with
  the previous `session` token. A brain that still holds that session
  (10 min) answers `resumed:true` and re-sends, in order, `status.set`, a
  full `screen.show` of the current screen regenerated from its model
  (never a replay of deltas), and `popup.show` if a popup is pending.
  Otherwise `resumed:false` and the launcher.
- On any disconnect the device flushes playback, stops capture, discards
  its retained screen and shows its local disconnected screen. On reconnect
  it discards everything from the old connection; sids and pids restart
  from the brain's next values. The brain cancels speech, abandons the
  playback stream, closes open transcription, tells the app
  (`on_link_down`) and keeps the app stack.

## 9. Limits (hard; enforced by both sides)

| Item | Limit |
| --- | --- |
| JSON message | 2048 bytes (`caps.max_msg` may lower it); target 512 bytes for BLE |
| JSON nesting | 16 levels of arrays and objects; the device answers deeper messages with `bad_json` before parsing them (its parser recurses per level on a small stack); v1 messages need 3 |
| Audio message | 1604 bytes |
| Strings | `title` 24, `label` 36, `value` 12, `footer` 40, `status.text` 12, `popup.text` 160, `text.append` 240, `rec.line` 200, `session` 64 chars; the brain truncates with an ellipsis |
| Items per list message | 16 |
| Text retained on the device | `caps.text_cap` |
| Recording lines retained | `caps.rec_lines` |
| Characters | UTF-8; the device font covers printable ASCII plus a small symbol set; the brain maps other characters to ASCII fallbacks |

## 10. BLE transport

One GATT service with characteristics CTRL_TX (notify, device to phone),
CTRL_RX (write without response, phone to device), AUDIO_TX (notify),
AUDIO_RX (write without response) and INFO (read: proto, firmware,
capabilities as a JSON object), plus the standard Battery (0x180F) and
Device Information (0x180A) services. Encrypted access only (bonded, LE
Secure Connections, 6-digit passkey shown on the device). MTU 517, 2M PHY,
data length 251.

| Item | UUID |
| --- | --- |
| Service | `b5a3f0a0-7d2e-4c93-9a41-3e1f6d2c8b10` |
| CTRL_TX (notify) | `b5a3f0a1-7d2e-4c93-9a41-3e1f6d2c8b10` |
| CTRL_RX (write without response) | `b5a3f0a2-7d2e-4c93-9a41-3e1f6d2c8b10` |
| AUDIO_TX (notify) | `b5a3f0a3-7d2e-4c93-9a41-3e1f6d2c8b10` |
| AUDIO_RX (write without response) | `b5a3f0a4-7d2e-4c93-9a41-3e1f6d2c8b10` |
| INFO (read) | `b5a3f0a5-7d2e-4c93-9a41-3e1f6d2c8b10` |

The device advertises the service UUID (name in the scan response).
Constants live in `brain/pocket_brain/protocol/ble.py`; the firmware
(`firmware/components/link/ble_link.cpp`) and the Android brain copy them
from there. Every characteristic, and the subscription descriptors of the
notifying ones, require an encrypted **and authenticated** link: the
central must have bonded by typing the passkey the device displays
(device IO capability DisplayOnly, MITM on, Secure Connections preferred).
A central that paired without the passkey (Just Works) gets
"insufficient authentication" on every access. The device sends a
Security Request as soon as a central connects, so a bonded central
encrypts at once and a new one is asked to pair before it touches the
service. The device counts the link as up, and sends `hello`, once the
link is encrypted and the central has subscribed to CTRL_TX; the central
should subscribe to CTRL_TX and AUDIO_TX before expecting any message.
INFO reads as one JSON object, for example
`{"t":"info","proto":1,"dev":"esp32s3-1a2b3c","fw":"0.2","model":"ws-amoled-1.8","name":"pocket","max_msg":2048,"max_audio":1604,"mtu":517,"mic":["pcm16","adpcm"],"spk":["pcm16","adpcm"]}`.
The central reconnects on its own (the device only advertises again), so
the section 8 backoff is the central's; a `bye` hold on the device means
it drops the central and stops advertising for that long. The device asks
for a 15 to 30 ms connection interval while audio or a turn is active and
60 to 100 ms with slave latency 2 otherwise, data length 251 and the 2M
PHY; the central may refuse any of these.

Fragment header, 2 bytes before the payload: byte 0 bits 7-6 position
(`01` first, `00` middle, `10` last, `11` single), bit 5 channel (0 control,
1 audio), bits 4-0 counter modulo 32; byte 1 reserved 0. A first or single
fragment carries the total message length as a uint16 little-endian before
the payload. The counter advances by one per fragment on a channel. A
fragment therefore carries `mtu - 3 - 2` payload bytes (`- 2` more for a
first or single fragment). Reassembly buffer 2048 bytes for control, 1604
for audio; a gap in the counter discards the partial message and reports
`error bad_frag`; a declared length over the buffer reports `error too_big`.
A rejected message is reported exactly once: the rest of its fragments are
dropped silently until its last one or the next first or single fragment.
Both ends report with the section 7 `error` message (`code` `bad_frag` or
`too_big`, `msg` the detail); a sender whose fragment was refused by the
radio keeps advancing its counter, so the receiver sees a gap rather than
two messages glued together.
Audio messages are sized to fit one fragment at MTU 517 (20 ms adpcm =
168 bytes). Defaults on BLE: `adpcm` both ways, `chunk_ms` 20, `preroll_ms`
600, and `welcome.audio.ahead_ms` by the section 6 rule with the same
1000 ms margin (near `play_buf_ms - 1000`, at most 2500). Reference
fragments for several MTUs are in
`brain/pocket_brain/protocol/vectors/ble_framing.json` (regenerate with
`brain/tools/gen_ble_vectors.py`).

The send-ahead on BLE is capped at 1200 ms (`BLE_AHEAD_MS`). The central's
stack queues the audio it has been handed, so a brain-side `audio.stop`
takes effect only once the frames already queued have crossed the air:
about a second at that cap. The device-side push-to-talk flush is not
affected. A longer send-ahead buys nothing on a link with a fixed
connection interval, and it would only lengthen that delay.

Ordering across the two channels is not guaranteed in either direction.
Each side sends control fragments ahead of audio fragments it still has
queued, so a screen update or `audio.stop` never waits behind the seconds
of speech sent ahead; `audio.play` and `audio.end` are the exception and
travel in the audio lane, which keeps them in order with the frames of
their stream. A receiver must therefore treat a frame for a stream it has
not seen `audio.play` for, or for one already stopped, as droppable, and
must not rely on a control message arriving after the audio it followed.

## 11. Versioning

- `proto` is a single major integer. Same major required; otherwise
  `bye {reason:"proto"}`.
- Additive changes (new optional fields, message types, screen types, audio
  formats) do not bump `proto`. They are advertised through `caps` (device)
  and `features` (brain) and ignored when unknown: receivers ignore unknown
  fields and unknown `t` values silently.
- Renaming, removing or changing the meaning of a field bumps `proto`.

## 12. Message catalogue

Device to brain: `hello`, `ping`, `pong`, `ev.select`, `ev.key`, `ev.tap`,
`ev.ptt`, `ev.popup`, `ev.audio`, `ev.settings`, `ev.battery`, `ev.local`,
`error`, audio frames.

Brain to device: `welcome`, `bye`, `ping`, `pong`, `time`, `status.set`,
`screen.show`, `list.items`, `list.item`, `list.sel`, `text.append`,
`text.body`, `text.title`, `text.footer`, `meter.set`, `rec.line`,
`rec.lines`, `rec.state`, `popup.show`, `popup.hide`, `mic.start`,
`mic.stop`, `audio.play`, `audio.end`, `audio.stop`, `settings.set`,
`error`, audio frames.
