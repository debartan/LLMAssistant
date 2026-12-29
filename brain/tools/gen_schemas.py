"""Write pocket_brain/protocol/schema/<type>.json for every message type.

The schemas are generated from the tables below so that the files stay
uniform; the files are committed and ``tests/test_protocol_schema.py``
fails when they drift from this script. Run from ``brain/``::

    python tools/gen_schemas.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pocket_brain.protocol import limits as L  # noqa: E402
from pocket_brain.protocol.catalogue import ALL_TYPES, DEVICE_TO_BRAIN, schema_dir  # noqa: E402

STR = {"type": "string"}
INT = {"type": "integer"}
BOOL = {"type": "boolean"}


def s(maxlen: int) -> dict:
    return {"type": "string", "maxLength": maxlen}


def rng(lo: int, hi: int) -> dict:
    return {"type": "integer", "minimum": lo, "maximum": hi}


def enum(*values: str) -> dict:
    return {"type": "string", "enum": list(values)}


SID = rng(1, 65535)
# hello.dev: 1..MAX_DEV_ID_CHARS of A-Z a-z 0-9 . _ : -; hello.fw: 1..64 printable ASCII.
DEV_ID = {"type": "string", "pattern": "^[A-Za-z0-9._:-]+$", "minLength": 1, "maxLength": L.MAX_DEV_ID_CHARS}
FW_VERSION = {"type": "string", "pattern": "^[ -~]+$", "minLength": 1, "maxLength": 64}
DEV_STREAM = rng(L.DEVICE_STREAM_MIN, L.DEVICE_STREAM_MAX)
BRAIN_STREAM = rng(L.BRAIN_STREAM_MIN, L.BRAIN_STREAM_MAX)
FMT = enum("pcm16", "adpcm", "opus")
KEY = enum("up", "down", "select", "back", "long")
ITEM = {
    "type": "object",
    "properties": {"id": STR, "label": s(L.MAX_LABEL), "value": s(L.MAX_VALUE)},
    "required": ["id", "label"],
}
ITEMS = {"type": "array", "items": ITEM, "maxItems": L.MAX_LIST_ITEMS_PER_MESSAGE}
LINES = {"type": "array", "items": s(L.MAX_REC_LINE), "maxItems": L.MAX_LIST_ITEMS_PER_MESSAGE}

# type -> (properties, required, example)
SPEC: dict[str, tuple[dict, list[str], dict]] = {
    "hello": (
        # dev keys the brain's session table and fw is logged (section 2):
        # both bounded and printable, as messages.Hello.validate enforces.
        {"proto": INT, "dev": DEV_ID, "fw": FW_VERSION, "model": STR, "screen": {"type": "object"},
         "caps": {"type": "object"}, "settings": {"type": "object"}, "battery": {"type": "object"},
         "session": STR, "auth": STR},
        ["proto", "dev", "fw"],
        {"proto": 1, "dev": "esp32s3-a1b2c3", "fw": "0.1.0", "model": "ws-amoled-1.8",
         "screen": {"w": 184, "h": 224, "cols": 30, "rows": 16},
         "caps": {"mic": ["pcm16", "adpcm"], "spk": ["pcm16", "adpcm"], "rate": 16000,
                  "play_buf_ms": 4000, "max_msg": 2048, "text_cap": 8192, "rec_lines": 6,
                  "list_max": 32, "input": ["buttons", "touch", "ptt"], "routes": ["device"],
                  "screens": ["list", "text", "popup", "meter", "recording"]},
         "settings": {"brightness": 80, "volume": 70, "input_mode": "both"},
         "battery": {"pct": -1, "charging": False, "usb": True}},
    ),
    "welcome": (
        {"proto": INT, "brain": STR, "session": STR, "resumed": BOOL, "time": INT,
         "tz_offset_min": INT, "audio": {"type": "object"}, "keepalive_s": rng(1, 3600),
         "features": {"type": "array", "items": STR}},
        ["proto", "brain", "session"],
        {"proto": 1, "brain": "pocket-brain 0.1.0", "session": "s-9f1c", "resumed": False,
         "time": 1798000000, "tz_offset_min": 480,
         "audio": {"mic": "pcm16", "spk": "pcm16", "rate": 16000, "chunk_ms": 40,
                   "preroll_ms": 200, "ahead_ms": L.ahead_ms_for(4000)},
         "keepalive_s": 10, "features": []},
    ),
    "bye": (
        {"reason": enum("proto", "auth", "busy"), "supported": {"type": "array", "items": INT}},
        ["reason"],
        {"reason": "proto", "supported": [1]},
    ),
    "ping": ({"ts": INT}, [], {"ts": 123456}),
    "pong": ({"ts": INT}, [], {"ts": 123456}),
    "time": ({"time": INT, "tz_offset_min": INT}, ["time"], {"time": 1798000000, "tz_offset_min": 480}),
    "error": (
        {"code": enum("bad_json", "too_big", "unknown_type", "bad_field", "no_screen", "bad_audio",
                      "bad_frag", "busy", "app", "proto", "auth"),
         "msg": STR, "ref": STR, "show": BOOL},
        ["code"],
        {"code": "too_big", "msg": "2310 > 2048", "ref": "screen.show", "show": False},
    ),
    "status.set": ({"text": s(L.MAX_STATUS_TEXT), "busy": BOOL}, [], {"text": "Chat", "busy": True}),
    "screen.show": (
        {"sid": SID, "type": enum("list", "text", "meter", "recording"), "title": s(L.MAX_TITLE),
         "ptt": enum("hold", "toggle", "off"), "keys": {"type": "array", "items": KEY},
         "items": ITEMS, "sel": rng(0, 65535), "body": STR, "footer": s(L.MAX_FOOTER), "follow": BOOL,
         "label": s(L.MAX_LABEL), "value": rng(0, 100), "mode": enum("progress", "level"),
         "text": s(L.MAX_VALUE), "state": enum("recording", "paused", "processing", "done"),
         "elapsed_ms": rng(0, 2**31 - 1), "lines": LINES, "hint": s(L.MAX_FOOTER)},
        ["sid", "type"],
        {"sid": 4, "type": "list", "title": "Notes", "sel": 0,
         "items": [{"id": "new", "label": "+ New recording"},
                   {"id": "20261228-091500-standup", "label": "Standup", "value": "12-28"}]},
    ),
    "list.items": ({"sid": SID, "items": ITEMS, "sel": rng(0, 65535)}, ["sid", "items"],
                   {"sid": 4, "items": [{"id": "a", "label": "Alpha"}], "sel": 0}),
    "list.item": ({"sid": SID, "idx": rng(0, 65535), "label": s(L.MAX_LABEL), "value": s(L.MAX_VALUE)},
                  ["sid", "idx"], {"sid": 4, "idx": 1, "value": "12-29"}),
    "list.sel": ({"sid": SID, "idx": rng(0, 65535)}, ["sid", "idx"], {"sid": 4, "idx": 2}),
    "text.append": ({"sid": SID, "text": s(L.MAX_TEXT_APPEND)}, ["sid", "text"],
                    {"sid": 5, "text": "The tallest mountain in Europe is "}),
    "text.body": ({"sid": SID, "body": STR}, ["sid", "body"], {"sid": 5, "body": ""}),
    "text.title": ({"sid": SID, "title": s(L.MAX_TITLE)}, ["sid", "title"], {"sid": 5, "title": "Chat"}),
    "text.footer": ({"sid": SID, "footer": s(L.MAX_FOOTER)}, ["sid", "footer"],
                    {"sid": 5, "footer": "Thinking..."}),
    "meter.set": ({"sid": SID, "value": rng(0, 100), "label": s(L.MAX_LABEL), "text": s(L.MAX_VALUE)},
                  ["sid"], {"sid": 6, "value": 63, "text": "15:00"}),
    "rec.line": ({"sid": SID, "text": s(L.MAX_REC_LINE), "replace": BOOL}, ["sid", "text"],
                 {"sid": 9, "text": "We agreed to ship on Friday."}),
    "rec.lines": ({"sid": SID, "lines": LINES}, ["sid", "lines"], {"sid": 9, "lines": ["First line."]}),
    "rec.state": ({"sid": SID, "state": enum("recording", "paused", "processing", "done"),
                   "hint": s(L.MAX_FOOTER)}, ["sid", "state"],
                  {"sid": 9, "state": "processing", "hint": "Finishing transcript..."}),
    "popup.show": ({"pid": SID, "text": s(L.MAX_POPUP_TEXT), "kind": enum("toast", "confirm"),
                    "ok": s(L.MAX_VALUE), "cancel": s(L.MAX_VALUE), "timeout_ms": rng(0, 600000)},
                   ["pid", "text"],
                   {"pid": 7, "text": "Stop and save?", "kind": "confirm", "ok": "Save", "cancel": "Keep going"}),
    "popup.hide": ({"pid": SID}, ["pid"], {"pid": 7}),
    "mic.start": ({"stream": BRAIN_STREAM, "fmt": FMT}, ["stream"], {"stream": 130, "fmt": "pcm16"}),
    "mic.stop": ({"stream": BRAIN_STREAM}, ["stream"], {"stream": 130}),
    "audio.play": ({"stream": BRAIN_STREAM, "fmt": FMT, "rate": INT, "preroll_ms": rng(0, 5000)}, ["stream"],
                   {"stream": 128, "fmt": "pcm16", "rate": 16000, "preroll_ms": 200}),
    "audio.end": ({"stream": BRAIN_STREAM}, ["stream"], {"stream": 128}),
    "audio.stop": ({"stream": BRAIN_STREAM}, [], {"stream": 128}),
    "settings.set": ({"brightness": rng(0, 100), "volume": rng(0, 100),
                      "input_mode": enum("buttons", "touch", "both")}, [], {"volume": 60}),
    "ev.select": ({"sid": SID, "idx": rng(0, 65535), "id": STR}, ["sid", "idx", "id"],
                  {"sid": 4, "idx": 1, "id": "20261228-091500-standup"}),
    "ev.key": ({"sid": SID, "key": KEY}, ["sid", "key"], {"sid": 5, "key": "back"}),
    "ev.tap": ({"sid": SID, "x": INT, "y": INT}, ["sid", "x", "y"], {"sid": 5, "x": 90, "y": 120}),
    "ev.ptt": ({"sid": SID, "state": enum("start", "stop"), "stream": DEV_STREAM}, ["sid", "state", "stream"],
               {"sid": 5, "state": "start", "stream": 5}),
    "ev.popup": ({"pid": SID, "result": enum("ok", "cancel", "timeout", "back")}, ["pid", "result"],
                 {"pid": 7, "result": "ok"}),
    "ev.audio": ({"stream": rng(0, 255), "state": enum("playing", "done", "stopped", "underrun"),
                  "played_ms": INT, "buffered_ms": INT}, ["stream", "state"],
                 {"stream": 128, "state": "playing", "played_ms": 1250, "buffered_ms": 1480}),
    "ev.settings": ({"brightness": rng(0, 100), "volume": rng(0, 100),
                     "input_mode": enum("buttons", "touch", "both")}, [], {"brightness": 60}),
    "ev.battery": ({"pct": rng(-1, 100), "charging": BOOL, "usb": BOOL}, ["pct"],
                   {"pct": 87, "charging": False, "usb": False}),
    "ev.local": ({"screen": {"type": ["string", "null"]}}, ["screen"], {"screen": "settings"}),
}


def build(kind: str) -> dict:
    props, required, example = SPEC[kind]
    direction = "device to brain" if kind in DEVICE_TO_BRAIN else "brain to device"
    if kind in DEVICE_TO_BRAIN and kind in ("ping", "pong", "error"):
        direction = "both directions"
    schema = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "$id": f"https://pocket.local/protocol/v1/{kind}.json",
        "title": kind,
        "description": f"{kind} ({direction}), protocol v{L.PROTO_VERSION}; see docs/PROTOCOL.md",
        "type": "object",
        "properties": {"t": {"const": kind}, **props},
        "required": ["t", *required],
        "examples": [{"t": kind, **example}],
    }
    return schema


def main() -> int:
    missing = set(ALL_TYPES) - set(SPEC)
    extra = set(SPEC) - set(ALL_TYPES)
    if missing or extra:
        print(f"catalogue/spec mismatch: missing={sorted(missing)} extra={sorted(extra)}", file=sys.stderr)
        return 1
    out_dir = schema_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    for kind in ALL_TYPES:
        path = out_dir / f"{kind.replace('.', '_')}.json"
        path.write_text(json.dumps(build(kind), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {len(ALL_TYPES)} schemas to {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
