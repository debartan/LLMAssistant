"""Everything an app may need, bundled so apps take one argument. The
providers are chosen by the settings; apps only see the interfaces."""

from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass, field

from ..clock import Clock, RealClock
from ..config import Settings
from .llm import LLM, EchoLLM, NullLLM
from .notes_store import NotesStore
from .stt import NullSTT, SpeechToText
from .tts import NullTTS, TextToSpeech

log = logging.getLogger(__name__)


@dataclass
class Services:
    settings: Settings
    stt: SpeechToText
    tts: TextToSpeech
    llm: LLM
    clock: Clock
    notes: NotesStore = field(default_factory=lambda: NotesStore("./notes"))

    async def close(self) -> None:
        """Stop the providers that hold processes or connections (a
        pre-spawned piper, a model client). Safe to call more than once."""
        for service in (self.tts, self.stt, self.llm):
            close = getattr(service, "close", None)
            if close is None:
                continue
            try:
                result = close()
                if inspect.isawaitable(result):
                    await result
            except Exception:  # noqa: BLE001
                log.exception("closing %s failed", getattr(service, "name", type(service).__name__))


def build_llm(settings: Settings) -> LLM:
    kind = settings.llm_provider
    if kind == "echo":
        return EchoLLM()
    if kind in ("none", ""):
        log.warning("LLM_PROVIDER is 'none': the Chat app will not work and Notes saves transcripts without a summary")
        return NullLLM()
    if kind == "openai_compat":
        from .llm import OpenAICompatLLM

        return OpenAICompatLLM(settings.llm_base_url, settings.llm_model, settings.llm_api_key)
    if kind == "agent_sdk":
        from .llm import AgentSdkLLM

        return AgentSdkLLM(settings.llm_model)
    raise ValueError(f"unknown LLM_PROVIDER {kind!r}")


def build_stt(settings: Settings) -> SpeechToText:
    kind = settings.stt_provider
    if kind in ("none", ""):
        log.warning("STT_PROVIDER is 'none': voice input will not be transcribed")
        return NullSTT()
    if kind == "local":
        from .stt import FasterWhisperSTT

        return FasterWhisperSTT(settings.whisper_model, settings.whisper_device)
    if kind == "scripted":
        from .stt import ScriptedSTT

        return ScriptedSTT(settings.scripted_text)
    raise ValueError(f"unknown STT_PROVIDER {kind!r}")


def build_tts(settings: Settings) -> TextToSpeech:
    kind = settings.tts_provider
    if kind in ("none", ""):
        log.warning("TTS_PROVIDER is 'none': replies are shown on screen only")
        return NullTTS()
    if kind == "piper":
        from .tts import PiperTTS

        return PiperTTS(settings.piper_bin, settings.piper_model)
    if kind == "silence":
        from .tts import SilenceTTS

        return SilenceTTS()
    raise ValueError(f"unknown TTS_PROVIDER {kind!r}")


def build_services(settings: Settings, clock: Clock | None = None) -> Services:
    return Services(settings=settings, stt=build_stt(settings), tts=build_tts(settings), llm=build_llm(settings),
                    clock=clock or RealClock(), notes=NotesStore(settings.notes_dir))


__all__ = ["Services", "build_services", "build_llm", "build_stt", "build_tts", "SpeechToText",
           "TextToSpeech", "LLM", "NotesStore"]
