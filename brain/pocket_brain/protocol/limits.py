"""Every number in docs/PROTOCOL.md, in one place."""

PROTO_VERSION = 1

# Section 9: hard message limits.
MAX_JSON_BYTES = 2048
TARGET_JSON_BYTES = 512
MAX_AUDIO_BYTES = 1604
AUDIO_HEADER_BYTES = 4
# Nesting of arrays and objects (the whole message is level 1). The
# device prescans and answers deeper text with bad_json before parsing
# it; the brain refuses to decode or emit deeper JSON. v1 messages need 3.
MAX_JSON_DEPTH = 16

# Section 9: string caps (characters).
MAX_TITLE = 24
MAX_LABEL = 36
MAX_VALUE = 12
MAX_FOOTER = 40
MAX_STATUS_TEXT = 12
MAX_POPUP_TEXT = 160
MAX_TEXT_APPEND = 240
MAX_REC_LINE = 200
MAX_LIST_ITEMS_PER_MESSAGE = 16

# Sizes the device advertises in hello.caps and the brain must respect.
DEFAULT_MAX_MSG = MAX_JSON_BYTES
DEFAULT_TEXT_CAP = 8192
DEFAULT_REC_LINES = 6
DEFAULT_LIST_MAX = 32
DEFAULT_PLAY_BUF_MS = 2000

# Section 2: hello.dev is the registry key and appears in every log line.
MAX_DEV_ID_CHARS = 64
# Section 2: the session token issued in welcome and repeated in hello.
# The device keeps it in a fixed buffer across deep sleep, so a longer
# one is a bad_field in either direction.
MAX_SESSION_TOKEN_CHARS = 64

# Section 5: stream id ranges.
DEVICE_STREAM_MIN = 1
DEVICE_STREAM_MAX = 127
BRAIN_STREAM_MIN = 128
BRAIN_STREAM_MAX = 255
LATE_FRAME_GRACE_MS = 100
# Longest captures the brain accepts frames for (bytes beyond are dropped):
# a push-to-talk utterance, and a brain-started capture without an app limit.
MAX_PTT_CAPTURE_S = 120
DEFAULT_BRAIN_CAPTURE_S = 3600

# Section 6: audio.
SAMPLE_RATE = 16000
BYTES_PER_SAMPLE = 2
MIC_FRAME_MS = 20
MIC_FRAME_SAMPLES = SAMPLE_RATE * MIC_FRAME_MS // 1000      # 320
DEFAULT_CHUNK_MS = 40
DEFAULT_PREROLL_MS = 200
BLE_PREROLL_MS = 600
UNDERRUN_GROWTH = 1.5
AUDIO_REPORT_MS = 250
# Send-ahead (welcome.audio.ahead_ms): derived from the device's speaker
# buffer so a bigger buffer buys more headroom against link stalls, kept
# AHEAD_MARGIN_MS below play_buf_ms so the preroll, a chunk and jitter still
# fit, and never above MAX_AHEAD_MS (an interruption flushes that much). The
# brain's AUDIO_AHEAD_MS setting can only lower it.
MIN_AHEAD_MS = 200
MAX_AHEAD_MS = 2500
AHEAD_MARGIN_MS = 1000          # ahead_ms never exceeds play_buf_ms - this (underrun growth included)


def ahead_ms_for(play_buf_ms: int, *, cap: int = MAX_AHEAD_MS, margin: int = AHEAD_MARGIN_MS) -> int:
    """Section 6 send-ahead for a device whose buffer holds ``play_buf_ms``."""
    return int(min(cap, max(MIN_AHEAD_MS, play_buf_ms - margin)))


DEFAULT_AHEAD_MS = ahead_ms_for(DEFAULT_PLAY_BUF_MS)        # a device with the default buffer: 1000

# Section 4: push-to-talk hold threshold on the device.
PTT_HOLD_MS = 150

# Section 8: keepalive and reconnection.
DEFAULT_KEEPALIVE_S = 10
KEEPALIVE_MISSES = 3
RECONNECT_BACKOFF_S = (1, 2, 4, 8, 15)
SESSION_KEEP_S = 600
HELLO_TIMEOUT_S = 2
TIME_RESEND_S = 24 * 3600
# A hello for a device id that is connected, without that connection's
# session token: the live link is pinged and gets this long to answer
# before the newcomer is refused with bye busy.
REPLACE_PROBE_S = 1.5
# Sessions kept at once (connected plus waiting for a resume); the oldest
# disconnected one is evicted beyond this, and bye busy is sent when every
# kept session is live.
MAX_SESSIONS = 32

# Section 10: BLE.
BLE_MTU = 517
BLE_FRAGMENT_PAYLOAD = BLE_MTU - 3 - 2   # ATT header and the 2-byte fragment header
BLE_REASSEMBLY_BYTES = 2048
BLE_CHUNK_MS = 20                        # 20 ms adpcm = 168 bytes, one fragment at MTU 517
BLE_AHEAD_MARGIN_MS = 1000               # ahead_ms on BLE stays this far below play_buf_ms
BLE_AHEAD_MS = 1200                      # cap on BLE: the central's stack queues what it is handed, so a
                                         # brain-side audio.stop lands only after that much air time; a
                                         # link with a fixed connection interval gains nothing from more

# Truncation marker; the device font is ASCII, so no real ellipsis.
ELLIPSIS = "..."
