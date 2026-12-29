"""JSON messages of protocol v1 (docs/PROTOCOL.md sections 2 to 8).

One dataclass per message type. ``encode()`` produces the compact JSON bytes
that go on the wire, clipping string fields to the limits of section 9;
``decode()`` turns wire bytes back into a message, tolerating unknown types
and unknown fields as section 11 requires and raising ``ProtocolError`` for
anything malformed.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, fields
from typing import Any, ClassVar

from . import limits as L

JsonDict = dict[str, Any]


class ProtocolError(ValueError):
    """A message that violates the protocol. ``code`` matches section 7."""

    def __init__(self, code: str, msg: str, ref: str | None = None) -> None:
        super().__init__(f"{code}: {msg}")
        self.code = code
        self.msg = msg
        self.ref = ref


def clip(text: str | None, limit: int) -> str | None:
    """Truncate ``text`` to ``limit`` characters, ending in an ellipsis."""
    if text is None or len(text) <= limit:
        return text
    keep = max(0, limit - len(L.ELLIPSIS))
    return text[:keep] + L.ELLIPSIS


def json_depth(obj: Any) -> int:
    """Nesting depth of a decoded JSON value: 0 for a scalar, 1 for a flat
    object or array, as the device counts it (section 9). Iterative, so a
    deep value cannot overflow the stack."""
    depth = 0
    stack: list[tuple[Any, int]] = [(obj, 1)]
    while stack:
        value, level = stack.pop()
        if isinstance(value, dict):
            children: Any = value.values()
        elif isinstance(value, list):
            children = value
        else:
            continue
        depth = max(depth, level)
        for child in children:
            if isinstance(child, (dict, list)):
                stack.append((child, level + 1))
    return depth


def encode_dict(payload: JsonDict, *, max_bytes: int = L.MAX_JSON_BYTES) -> bytes:
    if json_depth(payload) > L.MAX_JSON_DEPTH:
        # The device would answer bad_json; a brain message this deep is a bug here.
        raise ProtocolError("bad_field", f"nesting deeper than {L.MAX_JSON_DEPTH}", payload.get("t"))
    data = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(data) > max_bytes:
        raise ProtocolError("too_big", f"{len(data)} > {max_bytes}", payload.get("t"))
    return data


# --------------------------------------------------------------- registry

_REGISTRY: dict[str, type["Message"]] = {}


def register(cls: type["Message"]) -> type["Message"]:
    if not cls.T:
        raise ValueError(f"{cls.__name__} has no type")
    if cls.T in _REGISTRY:
        raise ValueError(f"message type {cls.T!r} registered twice")
    _REGISTRY[cls.T] = cls
    return cls


def message_types() -> dict[str, type["Message"]]:
    return dict(_REGISTRY)


# ------------------------------------------------------------ validation

_MISSING = object()


def _typed(d: JsonDict, name: str, kind: type | tuple[type, ...], *, required: bool = False,
           default: Any = None, ref: str = "") -> Any:
    value = d.get(name, _MISSING)
    if value is _MISSING or value is None:
        if required:
            raise ProtocolError("bad_field", f"missing {name}", ref)
        return default
    if kind is int and isinstance(value, bool):
        raise ProtocolError("bad_field", f"{name} must be an integer", ref)
    if kind is float and isinstance(value, int) and not isinstance(value, bool):
        return float(value)
    if not isinstance(value, kind):
        want = kind.__name__ if isinstance(kind, type) else "/".join(k.__name__ for k in kind)
        raise ProtocolError("bad_field", f"{name} must be {want}", ref)
    return value


def _enum(value: Any, allowed: tuple[str, ...], name: str, ref: str) -> str:
    if value not in allowed:
        raise ProtocolError("bad_field", f"{name} must be one of {allowed}", ref)
    return value


def _range(value: int, lo: int, hi: int, name: str, ref: str) -> int:
    if not lo <= value <= hi:
        raise ProtocolError("bad_field", f"{name} must be in {lo}..{hi}", ref)
    return value


def _str_list(d: JsonDict, name: str, ref: str, *, required: bool = False) -> list[str] | None:
    raw = _typed(d, name, list, required=required, ref=ref)
    if raw is None:
        return None
    for item in raw:
        if not isinstance(item, str):
            raise ProtocolError("bad_field", f"{name} must contain strings", ref)
    return list(raw)


# ------------------------------------------------------------------ base


@dataclass(kw_only=True)
class Message:
    """Base class. ``T`` is the wire type; subclasses declare their fields."""

    T: ClassVar[str] = ""
    #: String fields clipped on encode: field name -> character limit.
    STR_LIMITS: ClassVar[dict[str, int]] = {}
    #: Fields that were present on the wire but are unknown to this version.
    extra: JsonDict = field(default_factory=dict, repr=False, compare=False)

    # -- encoding -------------------------------------------------------

    def to_dict(self) -> JsonDict:
        out: JsonDict = {"t": self.T}
        for f in fields(self):
            if f.name == "extra":
                continue
            value = getattr(self, f.name)
            if value is None:
                continue
            limit = self.STR_LIMITS.get(f.name)
            if limit is not None and isinstance(value, str):
                value = clip(value, limit)
            out[f.name] = _plain(value)
        return out

    def encode(self, *, max_bytes: int = L.MAX_JSON_BYTES) -> bytes:
        self.validate()
        return encode_dict(self.to_dict(), max_bytes=max_bytes)

    # -- decoding -------------------------------------------------------

    @classmethod
    def from_dict(cls, d: JsonDict) -> "Message":
        known = {f.name for f in fields(cls)} - {"extra"}
        kwargs = cls._parse(d)
        extra = {k: v for k, v in d.items() if k not in known and k != "t"}
        msg = cls(**kwargs, extra=extra)
        msg.validate()
        return msg

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        """Pull the known fields out of ``d`` with type checks. Subclasses
        override to declare required fields; the default accepts whatever
        matches a field name."""
        known = {f.name: f for f in fields(cls) if f.name != "extra"}
        return {k: d[k] for k in known if k in d}

    def validate(self) -> None:
        """Semantic checks beyond types. Raises ProtocolError."""


def _plain(value: Any) -> Any:
    if isinstance(value, list):
        return [_plain(v) for v in value]
    if hasattr(value, "to_dict"):
        return value.to_dict()
    return value


@dataclass(kw_only=True)
class Unknown(Message):
    """A message whose type this version does not know (section 11)."""

    T: ClassVar[str] = ""
    kind: str
    payload: JsonDict = field(default_factory=dict)

    def to_dict(self) -> JsonDict:
        return {"t": self.kind, **self.payload}


# ------------------------------------------------------------ list items


@dataclass
class ListItemData:
    id: str
    label: str
    value: str | None = None

    def to_dict(self) -> JsonDict:
        out: JsonDict = {"id": self.id, "label": clip(self.label, L.MAX_LABEL)}
        if self.value is not None:
            out["value"] = clip(self.value, L.MAX_VALUE)
        return out

    @classmethod
    def from_dict(cls, d: Any, ref: str) -> "ListItemData":
        if not isinstance(d, dict):
            raise ProtocolError("bad_field", "list item must be an object", ref)
        return cls(
            id=_typed(d, "id", str, required=True, ref=ref),
            label=_typed(d, "label", str, required=True, ref=ref),
            value=_typed(d, "value", str, ref=ref),
        )


def _items(d: JsonDict, ref: str, *, required: bool) -> list[ListItemData] | None:
    raw = _typed(d, "items", list, required=required, ref=ref)
    if raw is None:
        return None
    if len(raw) > L.MAX_LIST_ITEMS_PER_MESSAGE:
        raise ProtocolError("bad_field", f"more than {L.MAX_LIST_ITEMS_PER_MESSAGE} items", ref)
    return [ListItemData.from_dict(x, ref) for x in raw]


# ----------------------------------------------------------- handshake

# hello.dev keys the session registry and is written to every log line of
# the session; hello.fw is logged too. Both are bounded and printable.
_DEV_ID = re.compile(r"[A-Za-z0-9._:-]{1,%d}" % L.MAX_DEV_ID_CHARS)
_PRINTABLE = re.compile(r"[\x20-\x7e]{1,64}")


@register
@dataclass(kw_only=True)
class Hello(Message):
    T: ClassVar[str] = "hello"
    proto: int
    dev: str
    fw: str
    model: str | None = None
    screen: JsonDict = field(default_factory=dict)
    caps: JsonDict = field(default_factory=dict)
    settings: JsonDict = field(default_factory=dict)
    battery: JsonDict = field(default_factory=dict)
    session: str | None = None
    auth: str | None = None

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(
            proto=_typed(d, "proto", int, required=True, ref=r),
            dev=_typed(d, "dev", str, required=True, ref=r),
            fw=_typed(d, "fw", str, required=True, ref=r),
            model=_typed(d, "model", str, ref=r),
            screen=_typed(d, "screen", dict, default={}, ref=r),
            caps=_typed(d, "caps", dict, default={}, ref=r),
            settings=_typed(d, "settings", dict, default={}, ref=r),
            battery=_typed(d, "battery", dict, default={}, ref=r),
            session=_typed(d, "session", str, ref=r),
            auth=_typed(d, "auth", str, ref=r),
        )

    def validate(self) -> None:
        if not _DEV_ID.fullmatch(self.dev):
            raise ProtocolError("bad_field", f"dev must be 1-{L.MAX_DEV_ID_CHARS} chars of A-Z a-z 0-9 . _ : -",
                                self.T)
        if not _PRINTABLE.fullmatch(self.fw):
            raise ProtocolError("bad_field", "fw must be 1-64 printable ASCII chars", self.T)
        if self.session is not None and not 1 <= len(self.session) <= L.MAX_SESSION_TOKEN_CHARS:
            raise ProtocolError("bad_field", f"session must be 1-{L.MAX_SESSION_TOKEN_CHARS} chars", self.T)

    # Convenience accessors with the defaults of section 2.
    def cap(self, name: str, default: Any) -> Any:
        return self.caps.get(name, default)


@register
@dataclass(kw_only=True)
class Welcome(Message):
    T: ClassVar[str] = "welcome"
    proto: int
    brain: str
    session: str
    resumed: bool = False
    time: int | None = None
    tz_offset_min: int | None = None
    audio: JsonDict = field(default_factory=dict)
    keepalive_s: int = L.DEFAULT_KEEPALIVE_S
    features: list[str] = field(default_factory=list)

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(
            proto=_typed(d, "proto", int, required=True, ref=r),
            brain=_typed(d, "brain", str, required=True, ref=r),
            session=_typed(d, "session", str, required=True, ref=r),
            resumed=_typed(d, "resumed", bool, default=False, ref=r),
            time=_typed(d, "time", int, ref=r),
            tz_offset_min=_typed(d, "tz_offset_min", int, ref=r),
            audio=_typed(d, "audio", dict, default={}, ref=r),
            keepalive_s=_typed(d, "keepalive_s", int, default=L.DEFAULT_KEEPALIVE_S, ref=r),
            features=_str_list(d, "features", r) or [],
        )

    def validate(self) -> None:
        if self.keepalive_s <= 0:
            raise ProtocolError("bad_field", "keepalive_s must be positive", self.T)
        if not 1 <= len(self.session) <= L.MAX_SESSION_TOKEN_CHARS:
            raise ProtocolError("bad_field", f"session must be 1-{L.MAX_SESSION_TOKEN_CHARS} chars", self.T)


@register
@dataclass(kw_only=True)
class Bye(Message):
    T: ClassVar[str] = "bye"
    reason: str
    supported: list[int] | None = None

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        supported = _typed(d, "supported", list, ref=r)
        if supported is not None and not all(isinstance(x, int) for x in supported):
            raise ProtocolError("bad_field", "supported must contain integers", r)
        return dict(reason=_typed(d, "reason", str, required=True, ref=r), supported=supported)

    def validate(self) -> None:
        _enum(self.reason, ("proto", "auth", "busy"), "reason", self.T)


@register
@dataclass(kw_only=True)
class Ping(Message):
    T: ClassVar[str] = "ping"
    t_ms: int | None = None

    def to_dict(self) -> JsonDict:
        out = {"t": self.T}
        if self.t_ms is not None:
            out["ts"] = self.t_ms
        return out

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        return dict(t_ms=_typed(d, "ts", int, ref=cls.T))


@register
@dataclass(kw_only=True)
class Pong(Message):
    T: ClassVar[str] = "pong"
    t_ms: int | None = None

    def to_dict(self) -> JsonDict:
        out = {"t": self.T}
        if self.t_ms is not None:
            out["ts"] = self.t_ms
        return out

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        return dict(t_ms=_typed(d, "ts", int, ref=cls.T))


@register
@dataclass(kw_only=True)
class Time(Message):
    T: ClassVar[str] = "time"
    time: int
    tz_offset_min: int = 0

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(time=_typed(d, "time", int, required=True, ref=r),
                    tz_offset_min=_typed(d, "tz_offset_min", int, default=0, ref=r))


@register
@dataclass(kw_only=True)
class Error(Message):
    T: ClassVar[str] = "error"
    code: str
    msg: str = ""
    ref: str | None = None
    show: bool = False

    CODES: ClassVar[tuple[str, ...]] = (
        "bad_json", "too_big", "unknown_type", "bad_field", "no_screen", "bad_audio",
        "bad_frag", "busy", "app", "proto", "auth",
    )

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(code=_typed(d, "code", str, required=True, ref=r),
                    msg=_typed(d, "msg", str, default="", ref=r),
                    ref=_typed(d, "ref", str, ref=r),
                    show=_typed(d, "show", bool, default=False, ref=r))

    def validate(self) -> None:
        _enum(self.code, self.CODES, "code", self.T)


# -------------------------------------------------------------- screens

SCREEN_TYPES = ("list", "text", "meter", "recording")
PTT_MODES = ("hold", "toggle", "off")
METER_MODES = ("progress", "level")
REC_STATES = ("recording", "paused", "processing", "done")
KEYS = ("up", "down", "select", "back", "long")


def _sid(d: JsonDict, ref: str, name: str = "sid") -> int:
    return _range(_typed(d, name, int, required=True, ref=ref), 1, 65535, name, ref)


def _lines(d: JsonDict, ref: str, *, required: bool) -> list[str] | None:
    lines = _str_list(d, "lines", ref, required=required)
    if lines is None:
        return None
    return [clip(x, L.MAX_REC_LINE) or "" for x in lines]


@register
@dataclass(kw_only=True)
class ScreenShow(Message):
    """Replace the current screen. Fields beyond ``sid``/``type``/``title``
    depend on ``type``; unused ones stay None and are not encoded."""

    T: ClassVar[str] = "screen.show"
    STR_LIMITS: ClassVar[dict[str, int]] = {
        "title": L.MAX_TITLE, "footer": L.MAX_FOOTER, "label": L.MAX_LABEL,
        "text": L.MAX_VALUE, "hint": L.MAX_FOOTER,
    }
    sid: int
    type: str
    title: str | None = None
    ptt: str | None = None
    keys: list[str] | None = None
    # list
    items: list[ListItemData] | None = None
    sel: int | None = None
    # text
    body: str | None = None
    footer: str | None = None
    follow: bool | None = None
    # meter
    label: str | None = None
    value: int | None = None
    mode: str | None = None
    text: str | None = None
    # recording
    state: str | None = None
    elapsed_ms: int | None = None
    lines: list[str] | None = None
    hint: str | None = None

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(
            sid=_sid(d, r),
            type=_typed(d, "type", str, required=True, ref=r),
            title=_typed(d, "title", str, ref=r),
            ptt=_typed(d, "ptt", str, ref=r),
            keys=_str_list(d, "keys", r),
            items=_items(d, r, required=False),
            sel=_typed(d, "sel", int, ref=r),
            body=_typed(d, "body", str, ref=r),
            footer=_typed(d, "footer", str, ref=r),
            follow=_typed(d, "follow", bool, ref=r),
            label=_typed(d, "label", str, ref=r),
            value=_typed(d, "value", int, ref=r),
            mode=_typed(d, "mode", str, ref=r),
            text=_typed(d, "text", str, ref=r),
            state=_typed(d, "state", str, ref=r),
            elapsed_ms=_typed(d, "elapsed_ms", int, ref=r),
            lines=_lines(d, r, required=False),
            hint=_typed(d, "hint", str, ref=r),
        )

    def to_dict(self) -> JsonDict:
        out = super().to_dict()
        if self.lines is not None:
            # Section 9 bounds every transcript line, in screen.show as in rec.line/rec.lines.
            out["lines"] = [clip(x, L.MAX_REC_LINE) or "" for x in self.lines]
        return out

    def validate(self) -> None:
        r = self.T
        _range(self.sid, 1, 65535, "sid", r)
        _enum(self.type, SCREEN_TYPES, "type", r)
        if self.ptt is not None:
            _enum(self.ptt, PTT_MODES, "ptt", r)
        for k in self.keys or []:
            _enum(k, KEYS, "keys", r)
        if self.type == "list":
            if self.items is None:
                raise ProtocolError("bad_field", "list needs items", r)
            if self.sel is not None:
                _range(self.sel, 0, max(0, len(self.items) - 1), "sel", r)
        elif self.type == "meter":
            if self.mode is not None:
                _enum(self.mode, METER_MODES, "mode", r)
            if self.value is not None:
                _range(self.value, 0, 100, "value", r)
        elif self.type == "recording":
            if self.state is not None:
                _enum(self.state, REC_STATES, "state", r)
            if self.lines is not None and len(self.lines) > L.MAX_LIST_ITEMS_PER_MESSAGE:
                raise ProtocolError("bad_field", "too many lines", r)


@register
@dataclass(kw_only=True)
class ListItems(Message):
    T: ClassVar[str] = "list.items"
    sid: int
    items: list[ListItemData]
    sel: int | None = None

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(sid=_sid(d, r), items=_items(d, r, required=True), sel=_typed(d, "sel", int, ref=r))

    def validate(self) -> None:
        if self.sel is not None:
            _range(self.sel, 0, max(0, len(self.items) - 1), "sel", self.T)


@register
@dataclass(kw_only=True)
class ListItem(Message):
    T: ClassVar[str] = "list.item"
    STR_LIMITS: ClassVar[dict[str, int]] = {"label": L.MAX_LABEL, "value": L.MAX_VALUE}
    sid: int
    idx: int
    label: str | None = None
    value: str | None = None

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(sid=_sid(d, r), idx=_typed(d, "idx", int, required=True, ref=r),
                    label=_typed(d, "label", str, ref=r), value=_typed(d, "value", str, ref=r))

    def validate(self) -> None:
        _range(self.idx, 0, 65535, "idx", self.T)


@register
@dataclass(kw_only=True)
class ListSel(Message):
    T: ClassVar[str] = "list.sel"
    sid: int
    idx: int

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(sid=_sid(d, r), idx=_typed(d, "idx", int, required=True, ref=r))

    def validate(self) -> None:
        _range(self.idx, 0, 65535, "idx", self.T)


@register
@dataclass(kw_only=True)
class TextAppend(Message):
    T: ClassVar[str] = "text.append"
    STR_LIMITS: ClassVar[dict[str, int]] = {"text": L.MAX_TEXT_APPEND}
    sid: int
    text: str

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(sid=_sid(d, r), text=_typed(d, "text", str, required=True, ref=r))


@register
@dataclass(kw_only=True)
class TextBody(Message):
    T: ClassVar[str] = "text.body"
    sid: int
    body: str

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(sid=_sid(d, r), body=_typed(d, "body", str, required=True, ref=r))


@register
@dataclass(kw_only=True)
class TextTitle(Message):
    T: ClassVar[str] = "text.title"
    STR_LIMITS: ClassVar[dict[str, int]] = {"title": L.MAX_TITLE}
    sid: int
    title: str

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(sid=_sid(d, r), title=_typed(d, "title", str, required=True, ref=r))


@register
@dataclass(kw_only=True)
class TextFooter(Message):
    T: ClassVar[str] = "text.footer"
    STR_LIMITS: ClassVar[dict[str, int]] = {"footer": L.MAX_FOOTER}
    sid: int
    footer: str

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(sid=_sid(d, r), footer=_typed(d, "footer", str, required=True, ref=r))


@register
@dataclass(kw_only=True)
class MeterSet(Message):
    T: ClassVar[str] = "meter.set"
    STR_LIMITS: ClassVar[dict[str, int]] = {"label": L.MAX_LABEL, "text": L.MAX_VALUE}
    sid: int
    value: int | None = None
    label: str | None = None
    text: str | None = None

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(sid=_sid(d, r), value=_typed(d, "value", int, ref=r),
                    label=_typed(d, "label", str, ref=r), text=_typed(d, "text", str, ref=r))

    def validate(self) -> None:
        if self.value is not None:
            _range(self.value, 0, 100, "value", self.T)


@register
@dataclass(kw_only=True)
class RecLine(Message):
    T: ClassVar[str] = "rec.line"
    STR_LIMITS: ClassVar[dict[str, int]] = {"text": L.MAX_REC_LINE}
    sid: int
    text: str
    replace: bool = False

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(sid=_sid(d, r), text=_typed(d, "text", str, required=True, ref=r),
                    replace=_typed(d, "replace", bool, default=False, ref=r))

    def to_dict(self) -> JsonDict:
        out = super().to_dict()
        if not self.replace:
            out.pop("replace", None)
        return out


@register
@dataclass(kw_only=True)
class RecLines(Message):
    T: ClassVar[str] = "rec.lines"
    sid: int
    lines: list[str]

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(sid=_sid(d, r), lines=_lines(d, r, required=True))

    def to_dict(self) -> JsonDict:
        out = super().to_dict()
        out["lines"] = [clip(x, L.MAX_REC_LINE) for x in self.lines]
        return out


@register
@dataclass(kw_only=True)
class RecState(Message):
    T: ClassVar[str] = "rec.state"
    STR_LIMITS: ClassVar[dict[str, int]] = {"hint": L.MAX_FOOTER}
    sid: int
    state: str
    hint: str | None = None

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(sid=_sid(d, r), state=_typed(d, "state", str, required=True, ref=r),
                    hint=_typed(d, "hint", str, ref=r))

    def validate(self) -> None:
        _enum(self.state, REC_STATES, "state", self.T)


@register
@dataclass(kw_only=True)
class PopupShow(Message):
    T: ClassVar[str] = "popup.show"
    STR_LIMITS: ClassVar[dict[str, int]] = {"text": L.MAX_POPUP_TEXT, "ok": L.MAX_VALUE, "cancel": L.MAX_VALUE}
    pid: int
    text: str
    kind: str = "toast"
    ok: str | None = None
    cancel: str | None = None
    timeout_ms: int | None = None

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(pid=_sid(d, r, "pid"), text=_typed(d, "text", str, required=True, ref=r),
                    kind=_typed(d, "kind", str, default="toast", ref=r),
                    ok=_typed(d, "ok", str, ref=r), cancel=_typed(d, "cancel", str, ref=r),
                    timeout_ms=_typed(d, "timeout_ms", int, ref=r))

    def validate(self) -> None:
        _range(self.pid, 1, 65535, "pid", self.T)
        _enum(self.kind, ("toast", "confirm"), "kind", self.T)
        if self.timeout_ms is not None:
            _range(self.timeout_ms, 0, 600000, "timeout_ms", self.T)


@register
@dataclass(kw_only=True)
class PopupHide(Message):
    T: ClassVar[str] = "popup.hide"
    pid: int

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        return dict(pid=_sid(d, cls.T, "pid"))


@register
@dataclass(kw_only=True)
class StatusSet(Message):
    T: ClassVar[str] = "status.set"
    STR_LIMITS: ClassVar[dict[str, int]] = {"text": L.MAX_STATUS_TEXT}
    text: str | None = None
    busy: bool | None = None

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(text=_typed(d, "text", str, ref=r), busy=_typed(d, "busy", bool, ref=r))


# ---------------------------------------------------------------- audio

AUDIO_FORMATS = ("pcm16", "adpcm", "opus")


def _stream(d: JsonDict, ref: str, lo: int, hi: int, *, required: bool = True) -> int | None:
    value = _typed(d, "stream", int, required=required, ref=ref)
    if value is None:
        return None
    return _range(value, lo, hi, "stream", ref)


@register
@dataclass(kw_only=True)
class MicStart(Message):
    T: ClassVar[str] = "mic.start"
    stream: int
    fmt: str = "pcm16"

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(stream=_stream(d, r, L.BRAIN_STREAM_MIN, L.BRAIN_STREAM_MAX),
                    fmt=_typed(d, "fmt", str, default="pcm16", ref=r))

    def validate(self) -> None:
        _enum(self.fmt, AUDIO_FORMATS, "fmt", self.T)


@register
@dataclass(kw_only=True)
class MicStop(Message):
    T: ClassVar[str] = "mic.stop"
    stream: int

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        return dict(stream=_stream(d, cls.T, L.BRAIN_STREAM_MIN, L.BRAIN_STREAM_MAX))


@register
@dataclass(kw_only=True)
class AudioPlay(Message):
    T: ClassVar[str] = "audio.play"
    stream: int
    fmt: str = "pcm16"
    rate: int = L.SAMPLE_RATE
    preroll_ms: int = L.DEFAULT_PREROLL_MS

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(stream=_stream(d, r, L.BRAIN_STREAM_MIN, L.BRAIN_STREAM_MAX),
                    fmt=_typed(d, "fmt", str, default="pcm16", ref=r),
                    rate=_typed(d, "rate", int, default=L.SAMPLE_RATE, ref=r),
                    preroll_ms=_typed(d, "preroll_ms", int, default=L.DEFAULT_PREROLL_MS, ref=r))

    def validate(self) -> None:
        _enum(self.fmt, AUDIO_FORMATS, "fmt", self.T)
        _range(self.preroll_ms, 0, 5000, "preroll_ms", self.T)


@register
@dataclass(kw_only=True)
class AudioEnd(Message):
    T: ClassVar[str] = "audio.end"
    stream: int

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        return dict(stream=_stream(d, cls.T, L.BRAIN_STREAM_MIN, L.BRAIN_STREAM_MAX))


@register
@dataclass(kw_only=True)
class AudioStop(Message):
    T: ClassVar[str] = "audio.stop"
    stream: int | None = None

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        return dict(stream=_stream(d, cls.T, L.BRAIN_STREAM_MIN, L.BRAIN_STREAM_MAX, required=False))


@register
@dataclass(kw_only=True)
class SettingsSet(Message):
    T: ClassVar[str] = "settings.set"
    brightness: int | None = None
    volume: int | None = None
    input_mode: str | None = None

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(brightness=_typed(d, "brightness", int, ref=r), volume=_typed(d, "volume", int, ref=r),
                    input_mode=_typed(d, "input_mode", str, ref=r))

    def validate(self) -> None:
        if self.brightness is not None:
            _range(self.brightness, 0, 100, "brightness", self.T)
        if self.volume is not None:
            _range(self.volume, 0, 100, "volume", self.T)
        if self.input_mode is not None:
            _enum(self.input_mode, INPUT_MODES, "input_mode", self.T)


INPUT_MODES = ("buttons", "touch", "both")


# --------------------------------------------------------------- events


@register
@dataclass(kw_only=True)
class EvSelect(Message):
    T: ClassVar[str] = "ev.select"
    sid: int
    idx: int
    id: str

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(sid=_sid(d, r), idx=_typed(d, "idx", int, required=True, ref=r),
                    id=_typed(d, "id", str, required=True, ref=r))


@register
@dataclass(kw_only=True)
class EvKey(Message):
    T: ClassVar[str] = "ev.key"
    sid: int
    key: str

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(sid=_sid(d, r), key=_typed(d, "key", str, required=True, ref=r))

    def validate(self) -> None:
        _enum(self.key, KEYS, "key", self.T)


@register
@dataclass(kw_only=True)
class EvTap(Message):
    T: ClassVar[str] = "ev.tap"
    sid: int
    x: int
    y: int

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(sid=_sid(d, r), x=_typed(d, "x", int, required=True, ref=r),
                    y=_typed(d, "y", int, required=True, ref=r))


@register
@dataclass(kw_only=True)
class EvPtt(Message):
    T: ClassVar[str] = "ev.ptt"
    sid: int
    state: str
    stream: int

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(sid=_sid(d, r), state=_typed(d, "state", str, required=True, ref=r),
                    stream=_stream(d, r, L.DEVICE_STREAM_MIN, L.DEVICE_STREAM_MAX))

    def validate(self) -> None:
        _enum(self.state, ("start", "stop"), "state", self.T)


@register
@dataclass(kw_only=True)
class EvPopup(Message):
    T: ClassVar[str] = "ev.popup"
    pid: int
    result: str

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(pid=_sid(d, r, "pid"), result=_typed(d, "result", str, required=True, ref=r))

    def validate(self) -> None:
        _enum(self.result, ("ok", "cancel", "timeout", "back"), "result", self.T)


@register
@dataclass(kw_only=True)
class EvAudio(Message):
    T: ClassVar[str] = "ev.audio"
    stream: int
    state: str
    played_ms: int = 0
    buffered_ms: int = 0

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(stream=_stream(d, r, 0, 255), state=_typed(d, "state", str, required=True, ref=r),
                    played_ms=_typed(d, "played_ms", int, default=0, ref=r),
                    buffered_ms=_typed(d, "buffered_ms", int, default=0, ref=r))

    def validate(self) -> None:
        _enum(self.state, ("playing", "done", "stopped", "underrun"), "state", self.T)


@register
@dataclass(kw_only=True)
class EvSettings(Message):
    T: ClassVar[str] = "ev.settings"
    brightness: int | None = None
    volume: int | None = None
    input_mode: str | None = None

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(brightness=_typed(d, "brightness", int, ref=r), volume=_typed(d, "volume", int, ref=r),
                    input_mode=_typed(d, "input_mode", str, ref=r))

    def validate(self) -> None:
        if self.brightness is not None:
            _range(self.brightness, 0, 100, "brightness", self.T)
        if self.volume is not None:
            _range(self.volume, 0, 100, "volume", self.T)
        if self.input_mode is not None:
            _enum(self.input_mode, INPUT_MODES, "input_mode", self.T)


@register
@dataclass(kw_only=True)
class EvBattery(Message):
    T: ClassVar[str] = "ev.battery"
    pct: int
    charging: bool = False
    usb: bool = False

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        r = cls.T
        return dict(pct=_typed(d, "pct", int, required=True, ref=r),
                    charging=_typed(d, "charging", bool, default=False, ref=r),
                    usb=_typed(d, "usb", bool, default=False, ref=r))

    def validate(self) -> None:
        _range(self.pct, -1, 100, "pct", self.T)


@register
@dataclass(kw_only=True)
class EvLocal(Message):
    T: ClassVar[str] = "ev.local"
    screen: str | None = None

    def to_dict(self) -> JsonDict:
        return {"t": self.T, "screen": self.screen}

    @classmethod
    def _parse(cls, d: JsonDict) -> JsonDict:
        return dict(screen=_typed(d, "screen", str, ref=cls.T))


# --------------------------------------------------------------- decode


def decode(data: bytes | str, *, max_bytes: int = L.MAX_JSON_BYTES) -> Message:
    """Wire bytes (or text) to a message. Raises ProtocolError."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    if len(data) > max_bytes:
        raise ProtocolError("too_big", f"{len(data)} > {max_bytes}")
    try:
        obj = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        # UnicodeDecodeError and JSONDecodeError are ValueErrors; CPython's
        # scanner raises RecursionError (a RuntimeError) on deep nesting.
        raise ProtocolError("bad_json", str(exc)[:80]) from exc
    if json_depth(obj) > L.MAX_JSON_DEPTH:
        raise ProtocolError("bad_json", f"nesting deeper than {L.MAX_JSON_DEPTH}")
    return from_dict(obj)


def from_dict(obj: Any) -> Message:
    if not isinstance(obj, dict) or not isinstance(obj.get("t"), str):
        raise ProtocolError("bad_field", "message must be an object with a string 't'")
    kind = obj["t"]
    cls = _REGISTRY.get(kind)
    if cls is None:
        return Unknown(kind=kind, payload={k: v for k, v in obj.items() if k != "t"})
    return cls.from_dict(obj)
