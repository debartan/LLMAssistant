"""What the brain knows about the connected device (from ``hello`` and the
events that update it)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .protocol import limits as L
from .protocol.messages import Hello

JsonDict = dict[str, Any]

FORMAT_PREFERENCE = ("pcm16", "adpcm")


@dataclass
class DeviceInfo:
    dev: str
    fw: str = ""
    model: str = ""
    screen: JsonDict = field(default_factory=dict)
    caps: JsonDict = field(default_factory=dict)
    settings: JsonDict = field(default_factory=dict)
    battery: JsonDict = field(default_factory=dict)
    local_screen: str | None = None

    @classmethod
    def from_hello(cls, hello: Hello) -> "DeviceInfo":
        return cls(dev=hello.dev, fw=hello.fw, model=hello.model or "", screen=dict(hello.screen),
                   caps=dict(hello.caps), settings=dict(hello.settings), battery=dict(hello.battery))

    def update_from_hello(self, hello: Hello) -> None:
        self.fw, self.model = hello.fw, hello.model or ""
        self.screen, self.caps = dict(hello.screen), dict(hello.caps)
        self.settings, self.battery = dict(hello.settings), dict(hello.battery)

    # -- capabilities with the defaults of PROTOCOL.md section 2

    def _cap_int(self, name: str, default: int) -> int:
        value = self.caps.get(name, default)
        return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else default

    def _cap_list(self, name: str, default: tuple[str, ...]) -> list[str]:
        value = self.caps.get(name)
        if isinstance(value, list) and all(isinstance(x, str) for x in value):
            return list(value)
        return list(default)

    @property
    def max_msg(self) -> int:
        return min(self._cap_int("max_msg", L.DEFAULT_MAX_MSG), L.MAX_JSON_BYTES)

    @property
    def text_cap(self) -> int:
        return self._cap_int("text_cap", L.DEFAULT_TEXT_CAP)

    @property
    def rec_lines(self) -> int:
        return max(1, self._cap_int("rec_lines", L.DEFAULT_REC_LINES))

    @property
    def list_max(self) -> int:
        return max(2, self._cap_int("list_max", L.DEFAULT_LIST_MAX))

    @property
    def play_buf_ms(self) -> int:
        return self._cap_int("play_buf_ms", L.DEFAULT_PLAY_BUF_MS)

    @property
    def rate(self) -> int:
        return self._cap_int("rate", L.SAMPLE_RATE)

    @property
    def mic_formats(self) -> list[str]:
        return self._cap_list("mic", ("pcm16",))

    @property
    def spk_formats(self) -> list[str]:
        return self._cap_list("spk", ("pcm16",))

    @property
    def routes(self) -> list[str]:
        return self._cap_list("routes", ("device",))

    @property
    def screen_types(self) -> list[str]:
        return self._cap_list("screens", ("list", "text", "popup", "meter", "recording"))

    @property
    def input_modes(self) -> list[str]:
        return self._cap_list("input", ("buttons", "touch", "ptt"))

    @property
    def available_input_modes(self) -> list[str]:
        """The ``input_mode`` values this device can run, decided from
        ``caps.input`` the way the firmware does: ``touch`` needs a touch
        controller, ``buttons`` needs buttons, and ``both`` is always
        offered because it disables nothing (a touchless device in
        ``both`` simply uses its buttons)."""
        caps = self.input_modes
        return [m for m in ("buttons", "touch") if m in caps] + ["both"]

    def clamp_settings(self, changes: JsonDict) -> JsonDict:
        """``settings.set`` values the device will accept as given:
        brightness and volume within 0..100, and an input mode it can run
        (anything else becomes ``both``, as the firmware clamps it)."""
        out = dict(changes)
        for key in ("brightness", "volume"):
            value = out.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                out[key] = max(0, min(100, int(value)))
        mode = out.get("input_mode")
        if isinstance(mode, str) and mode not in self.available_input_modes:
            out["input_mode"] = "both"
        return out

    @property
    def input_mode(self) -> str:
        mode = self.settings.get("input_mode")
        return mode if isinstance(mode, str) else "both"

    @property
    def has_touch(self) -> bool:
        return self.input_mode in ("touch", "both")

    @property
    def cols(self) -> int:
        value = self.screen.get("cols")
        return int(value) if isinstance(value, int) and value > 0 else 30

    @property
    def rows(self) -> int:
        value = self.screen.get("rows")
        return int(value) if isinstance(value, int) and value > 0 else 16

    def pick_format(self, direction: str, prefer: str | None = None) -> str | None:
        """Choose an audio format the device supports for ``mic`` or ``spk``."""
        supported = self.mic_formats if direction == "mic" else self.spk_formats
        order = [prefer] if prefer else []
        order += [f for f in FORMAT_PREFERENCE if f != prefer]
        for fmt in order:
            if fmt in supported:
                return fmt
        return None

    def ptt_hint(self) -> str:
        """Footer text that matches how the user starts push-to-talk."""
        return "Tap to talk" if self.input_mode == "touch" else "Hold to talk"
