from __future__ import annotations

import os
from dataclasses import dataclass, field


class ConfigError(RuntimeError):
    """Raised when required bridge configuration is missing or invalid."""


def parse_id_set(value: str | None) -> set[int]:
    """Parse a comma-separated list of Discord snowflake IDs into integers."""
    if not value:
        return set()
    ids: set[int] = set()
    for part in value.split(","):
        stripped = part.strip()
        if not stripped:
            continue
        try:
            ids.add(int(stripped))
        except ValueError as exc:
            raise ConfigError(f"Invalid Discord ID: {stripped}") from exc
    return ids


@dataclass(frozen=True)
class BridgeConfig:
    discord_bot_token: str
    openai_api_key: str = ""
    allowed_guild_ids: set[int] = field(default_factory=set)
    allowed_text_channel_ids: set[int] = field(default_factory=set)
    allowed_voice_channel_ids: set[int] = field(default_factory=set)
    allowed_user_ids: set[int] = field(default_factory=set)
    allowed_role_ids: set[int] = field(default_factory=set)
    hermes_cli_command: str = "hermes chat -q"
    hermes_timeout_seconds: int = 90
    wake_phrase: str = "hermes"
    stt_provider: str = "log_only"
    stt_model: str = "base"
    stt_hotwords: str = "Hermes"
    stt_min_utterance_ms: int = 600
    stt_cpu_threads: int = 4
    vad_threshold: int = 250
    silence_frames_to_close: int = 25
    voice_first: bool = True
    text_fallback: bool = True
    max_spoken_chars: int = 900
    realtime_enabled: bool = True
    realtime_model: str = "gpt-realtime-2.1"
    realtime_voice: str = "cedar"
    realtime_input_rate: int = 24_000
    realtime_send_audio_input: bool = False
    playback_prebuffer_ms: int = 400
    playback_bitrate_kbps: int = 64
    playback_expected_packet_loss: float = 0.30
    hermes_tool_enabled: bool = True
    hermes_toolsets: str = "web,browser,vision,terminal,code_execution,session_search,skills"
    auto_join_voice_channel_id: int | None = None
    speak_ready_on_join: bool = False
    voice_history_db: str = "voice-history.sqlite3"
    voice_soul_path: str = "SOUL.md"
    automation_db: str = "vc-automations.sqlite3"
    approval_text_channel_id: int | None = None
    automation_poll_seconds: int = 10
    review_context_text_channel_id: int | None = None
    review_context_max_age_minutes: int = 30
    review_context_history_limit: int = 20

    @classmethod
    def from_env(cls) -> "BridgeConfig":
        token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
        if not token:
            raise ConfigError("DISCORD_BOT_TOKEN is required")

        realtime_enabled = os.getenv("REALTIME_ENABLED", "true").strip().lower() not in {"0", "false", "no"}
        openai_key = os.getenv("OPENAI_API_KEY", "").strip()
        if realtime_enabled and not openai_key:
            raise ConfigError("OPENAI_API_KEY is required when REALTIME_ENABLED=true")

        return cls(
            discord_bot_token=token,
            openai_api_key=openai_key,
            allowed_guild_ids=parse_id_set(os.getenv("ALLOWED_GUILD_IDS")),
            allowed_text_channel_ids=parse_id_set(os.getenv("ALLOWED_TEXT_CHANNEL_IDS")),
            allowed_voice_channel_ids=parse_id_set(os.getenv("ALLOWED_VOICE_CHANNEL_IDS")),
            allowed_user_ids=parse_id_set(os.getenv("ALLOWED_USER_IDS")),
            allowed_role_ids=parse_id_set(os.getenv("ALLOWED_ROLE_IDS")),
            hermes_cli_command=os.getenv("HERMES_CLI_COMMAND", "hermes chat -q").strip() or "hermes chat -q",
            hermes_timeout_seconds=int(os.getenv("HERMES_TIMEOUT_SECONDS", "90")),
            wake_phrase=os.getenv("WAKE_PHRASE", "hermes").strip().lower() or "hermes",
            stt_provider=os.getenv("STT_PROVIDER", "log_only").strip().lower() or "log_only",
            stt_model=os.getenv("STT_MODEL", "base").strip() or "base",
            stt_hotwords=os.getenv(
                "STT_HOTWORDS",
                "Hermes",
            ).strip(),
            stt_min_utterance_ms=int(os.getenv("STT_MIN_UTTERANCE_MS", "600")),
            stt_cpu_threads=int(os.getenv("STT_CPU_THREADS", "4")),
            vad_threshold=int(os.getenv("VAD_THRESHOLD", "250")),
            silence_frames_to_close=int(os.getenv("SILENCE_FRAMES_TO_CLOSE", "25")),
            voice_first=os.getenv("VOICE_FIRST", "true").strip().lower() not in {"0", "false", "no"},
            text_fallback=os.getenv("TEXT_FALLBACK", "true").strip().lower() not in {"0", "false", "no"},
            max_spoken_chars=int(os.getenv("MAX_SPOKEN_CHARS", "900")),
            realtime_enabled=realtime_enabled,
            realtime_model=os.getenv("REALTIME_MODEL", "gpt-realtime-2.1").strip() or "gpt-realtime-2.1",
            realtime_voice=os.getenv("REALTIME_VOICE", "cedar").strip() or "cedar",
            realtime_input_rate=int(os.getenv("REALTIME_INPUT_RATE", "24000")),
            realtime_send_audio_input=os.getenv("REALTIME_SEND_AUDIO_INPUT", "false").strip().lower()
            not in {"0", "false", "no"},
            playback_prebuffer_ms=int(os.getenv("PLAYBACK_PREBUFFER_MS", "400")),
            playback_bitrate_kbps=int(os.getenv("PLAYBACK_BITRATE_KBPS", "64")),
            playback_expected_packet_loss=float(os.getenv("PLAYBACK_EXPECTED_PACKET_LOSS", "0.30")),
            hermes_tool_enabled=os.getenv("HERMES_TOOL_ENABLED", "false").strip().lower() not in {"0", "false", "no"},
            hermes_toolsets=os.getenv(
                "HERMES_TOOLSETS", "web,browser,vision,terminal,code_execution,session_search,skills"
            ).strip()
            or "web,browser,vision,terminal,code_execution,session_search,skills",
            auto_join_voice_channel_id=(
                int(os.environ["AUTO_JOIN_VOICE_CHANNEL_ID"])
                if os.getenv("AUTO_JOIN_VOICE_CHANNEL_ID", "").strip()
                else None
            ),
            speak_ready_on_join=os.getenv("SPEAK_READY_ON_JOIN", "false").strip().lower()
            not in {"0", "false", "no"},
            voice_history_db=os.getenv("VOICE_HISTORY_DB", "voice-history.sqlite3").strip()
            or "voice-history.sqlite3",
            voice_soul_path=os.getenv("VOICE_SOUL_PATH", "SOUL.md").strip() or "SOUL.md",
            automation_db=os.getenv("AUTOMATION_DB", "vc-automations.sqlite3").strip()
            or "vc-automations.sqlite3",
            approval_text_channel_id=(
                int(os.environ["APPROVAL_TEXT_CHANNEL_ID"])
                if os.getenv("APPROVAL_TEXT_CHANNEL_ID", "").strip()
                else None
            ),
            automation_poll_seconds=int(os.getenv("AUTOMATION_POLL_SECONDS", "10")),
            review_context_text_channel_id=(
                int(os.environ["REVIEW_CONTEXT_TEXT_CHANNEL_ID"])
                if os.getenv("REVIEW_CONTEXT_TEXT_CHANNEL_ID", "").strip()
                else None
            ),
            review_context_max_age_minutes=int(os.getenv("REVIEW_CONTEXT_MAX_AGE_MINUTES", "30")),
            review_context_history_limit=int(os.getenv("REVIEW_CONTEXT_HISTORY_LIMIT", "20")),
        )
