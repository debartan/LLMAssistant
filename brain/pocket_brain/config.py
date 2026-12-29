"""Settings from environment variables and an optional ``.env`` file."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def load_dotenv(path: str | os.PathLike[str] = ".env") -> None:
    """Load KEY=VALUE lines into the environment without overriding values
    that are already set. Tiny on purpose: no dependency for this."""
    p = Path(path)
    if not p.is_file():
        return
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


@dataclass
class Settings:
    host: str = field(default_factory=lambda: _env("HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: int(_env("PORT", "8765")))
    auth_token: str = field(default_factory=lambda: _env("AUTH_TOKEN", ""))

    llm_provider: str = field(default_factory=lambda: _env("LLM_PROVIDER", "echo").lower())
    llm_model: str = field(default_factory=lambda: _env("LLM_MODEL", ""))
    llm_base_url: str = field(default_factory=lambda: _env("LLM_BASE_URL", "http://localhost:11434"))
    llm_api_key: str = field(default_factory=lambda: _env("LLM_API_KEY", ""))

    stt_provider: str = field(default_factory=lambda: _env("STT_PROVIDER", "none").lower())
    whisper_model: str = field(default_factory=lambda: _env("WHISPER_MODEL", "base"))
    whisper_device: str = field(default_factory=lambda: _env("WHISPER_DEVICE", "cpu"))

    tts_provider: str = field(default_factory=lambda: _env("TTS_PROVIDER", "none").lower())
    piper_bin: str = field(default_factory=lambda: _env("PIPER_BIN", "piper"))
    piper_model: str = field(default_factory=lambda: _env("PIPER_MODEL", ""))

    notes_dir: str = field(default_factory=lambda: _env("NOTES_DIR", "./notes"))
    notes_partial_s: int = field(default_factory=lambda: int(_env("NOTES_PARTIAL_S", "30")))
    notes_max_s: int = field(default_factory=lambda: int(_env("NOTES_MAX_S", "3600")))

    # Audio pacing defaults handed to the device in welcome. The send-ahead
    # itself follows the device's play_buf_ms (PROTOCOL.md section 6);
    # AUDIO_AHEAD_MS is a cap on it, 2500 ms unless lowered.
    chunk_ms: int = field(default_factory=lambda: int(_env("AUDIO_CHUNK_MS", "40")))
    preroll_ms: int = field(default_factory=lambda: int(_env("AUDIO_PREROLL_MS", "200")))
    ahead_ms: int = field(default_factory=lambda: int(_env("AUDIO_AHEAD_MS", "2500")))
    keepalive_s: int = field(default_factory=lambda: int(_env("KEEPALIVE_S", "10")))
    # How long a disconnected session (apps, screens, conversation) is kept for a resume.
    session_keep_s: float = field(default_factory=lambda: float(_env("SESSION_KEEP_S", "600")))

    # One structured log line per voice turn (logger pocket_brain.turns).
    turn_log: bool = field(default_factory=lambda: _env("TURN_LOG", "1") not in ("0", "false", "no", ""))

    # Dev providers: STT_PROVIDER=scripted answers every capture with this text.
    scripted_text: str = field(default_factory=lambda: _env("SCRIPTED_TEXT", "What time is it"))
