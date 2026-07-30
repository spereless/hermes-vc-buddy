import pytest

from discord_vc_hermes_bridge.config import BridgeConfig, ConfigError, parse_id_set


def test_missing_discord_token_raises_clear_error(monkeypatch):
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "openai-test")

    with pytest.raises(ConfigError, match="DISCORD_BOT_TOKEN"):
        BridgeConfig.from_env()


def test_loads_realtime_and_stt_settings_from_env(monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "discord-token")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-test")
    monkeypatch.setenv("STT_MODEL", "small.en")
    monkeypatch.setenv("STT_HOTWORDS", "Hey Hermes, TENDIES")
    monkeypatch.setenv("STT_MIN_UTTERANCE_MS", "700")
    monkeypatch.setenv("STT_CPU_THREADS", "3")

    config = BridgeConfig.from_env()

    assert config.discord_bot_token == "discord-token"
    assert config.openai_api_key == "openai-test"
    assert config.stt_model == "small.en"
    assert config.stt_hotwords == "Hey Hermes, TENDIES"
    assert config.stt_min_utterance_ms == 700
    assert config.stt_cpu_threads == 3
    assert config.realtime_model == "gpt-realtime-2.1"


def test_defaults_to_hermes_only_wake_phrase_and_optional_review_channel(monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "discord-token")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-test")
    monkeypatch.delenv("WAKE_PHRASE", raising=False)
    monkeypatch.delenv("STT_HOTWORDS", raising=False)
    monkeypatch.setenv("REVIEW_CONTEXT_TEXT_CHANNEL_ID", "123456789")
    monkeypatch.setenv("REVIEW_CONTEXT_MAX_AGE_MINUTES", "45")
    monkeypatch.setenv("REVIEW_CONTEXT_HISTORY_LIMIT", "15")

    config = BridgeConfig.from_env()

    assert config.wake_phrase == "hermes"
    assert config.stt_hotwords == "Hermes"
    assert config.review_context_text_channel_id == 123456789
    assert config.review_context_max_age_minutes == 45
    assert config.review_context_history_limit == 15


def test_parse_id_set_ignores_empty_values():
    assert parse_id_set("123, 456,,789") == {123, 456, 789}
    assert parse_id_set("") == set()
    assert parse_id_set(None) == set()


def test_allowlists_parse_into_integer_sets(monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "discord-token")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-test")
    monkeypatch.setenv("ALLOWED_GUILD_IDS", "111,222")
    monkeypatch.setenv("ALLOWED_TEXT_CHANNEL_IDS", "333")
    monkeypatch.setenv("ALLOWED_USER_IDS", "444,555")
    monkeypatch.setenv("ALLOWED_ROLE_IDS", "666")

    config = BridgeConfig.from_env()

    assert config.allowed_guild_ids == {111, 222}
    assert config.allowed_text_channel_ids == {333}
    assert config.allowed_user_ids == {444, 555}
    assert config.allowed_role_ids == {666}


def test_voice_capture_settings_load_from_env(monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "discord-token")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-test")
    monkeypatch.setenv("WAKE_PHRASE", "Computer")
    monkeypatch.setenv("STT_PROVIDER", "local_whisper")
    monkeypatch.setenv("STT_MODEL", "tiny")
    monkeypatch.setenv("VAD_THRESHOLD", "123")
    monkeypatch.setenv("SILENCE_FRAMES_TO_CLOSE", "7")

    config = BridgeConfig.from_env()

    assert config.wake_phrase == "computer"
    assert config.stt_provider == "local_whisper"
    assert config.stt_model == "tiny"
    assert config.vad_threshold == 123
    assert config.silence_frames_to_close == 7


def test_realtime_requires_openai_key(monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "discord-token")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("REALTIME_ENABLED", "true")

    with pytest.raises(ConfigError, match="OPENAI_API_KEY"):
        BridgeConfig.from_env()


def test_playback_prebuffer_ms_defaults_and_parses(monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "discord-token")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-test")
    monkeypatch.delenv("PLAYBACK_PREBUFFER_MS", raising=False)

    assert BridgeConfig.from_env().playback_prebuffer_ms == 400

    monkeypatch.setenv("PLAYBACK_PREBUFFER_MS", "250")
    assert BridgeConfig.from_env().playback_prebuffer_ms == 250


def test_playback_encoder_resilience_defaults_and_parses(monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "discord-token")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-test")
    monkeypatch.delenv("PLAYBACK_BITRATE_KBPS", raising=False)
    monkeypatch.delenv("PLAYBACK_EXPECTED_PACKET_LOSS", raising=False)

    config = BridgeConfig.from_env()
    assert config.playback_bitrate_kbps == 64
    assert config.playback_expected_packet_loss == 0.30

    monkeypatch.setenv("PLAYBACK_BITRATE_KBPS", "80")
    monkeypatch.setenv("PLAYBACK_EXPECTED_PACKET_LOSS", "0.25")
    config = BridgeConfig.from_env()
    assert config.playback_bitrate_kbps == 80
    assert config.playback_expected_packet_loss == 0.25
