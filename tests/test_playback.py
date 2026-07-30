from discord_vc_hermes_bridge.playback import (
    DISCORD_FRAME_BYTES,
    DiscordPcmQueueSource,
    DiscordPlaybackController,
)

SILENCE_FRAME = b"\x00" * DISCORD_FRAME_BYTES


def chunk_20ms() -> bytes:
    return (b"\x10\x00") * 480


def test_realtime_pcm_is_converted_to_discord_frame():
    source = DiscordPcmQueueSource(input_rate=24_000)
    # 40 ms in: ratecv priming leaves less than 2x output on the first chunk,
    # so a single 20 ms feed does not fill a whole Discord frame yet.
    source.feed((b"\x10\x00") * 960)

    frame = source.read()

    assert len(frame) == DISCORD_FRAME_BYTES
    assert frame != SILENCE_FRAME


def test_clear_drops_queued_audio():
    source = DiscordPcmQueueSource(input_rate=24_000)
    source.feed(chunk_20ms())
    source.clear()
    assert source.played_ms == 0
    assert source.read() == b""


def test_source_returns_silence_during_mid_response_underrun():
    source = DiscordPcmQueueSource(input_rate=24_000, idle_timeout=5.0, response_gap_grace=5.0)
    source.feed((b"\x10\x00") * 960)  # one full frame plus a partial remainder

    assert source.read() != SILENCE_FRAME
    played_after_real_audio = source.played_ms
    assert source.underrun_silence_ms == 0
    assert source.read() == SILENCE_FRAME
    assert source.read() == SILENCE_FRAME
    # Silence filler is not model audio and must not advance played_ms,
    # but it is counted so the finish log can prove or rule out underruns.
    assert source.played_ms == played_after_real_audio
    assert source.underrun_silence_ms == 40


def test_source_defaults_tolerate_generation_pauses_and_tool_gaps():
    source = DiscordPcmQueueSource()
    assert source.idle_timeout == 4.0
    assert source.response_gap_grace == 3.0


def test_source_flushes_tail_and_ends_after_response_end():
    source = DiscordPcmQueueSource(input_rate=24_000, idle_timeout=5.0, response_gap_grace=0.0)
    source.feed((b"\x10\x00") * 720)  # 30 ms -> 1.5 Discord frames
    source.mark_response_end()

    first = source.read()
    assert len(first) == DISCORD_FRAME_BYTES
    second = source.read()
    assert len(second) == DISCORD_FRAME_BYTES
    assert second.endswith(b"\x00" * (DISCORD_FRAME_BYTES // 2))
    assert source.played_ms == source.fed_ms
    assert source.read() == b""


def test_source_bridges_response_gap_with_silence_within_grace():
    source = DiscordPcmQueueSource(input_rate=24_000, idle_timeout=5.0, response_gap_grace=5.0)
    source.feed(chunk_20ms())
    source.mark_response_end()

    assert source.read() != SILENCE_FRAME
    assert source.read() == SILENCE_FRAME

    source.feed(chunk_20ms())
    assert source.read() != SILENCE_FRAME
    assert source.played_ms == source.fed_ms
    # Grace-window bridging silence is expected, not an underrun.
    assert source.underrun_silence_ms == 0


def test_source_ends_when_feed_stalls_beyond_idle_timeout():
    source = DiscordPcmQueueSource(input_rate=24_000, idle_timeout=0.0, response_gap_grace=5.0)
    source.feed(chunk_20ms())

    assert source.read() != SILENCE_FRAME
    assert source.read() == b""


class FakeVoiceClient:
    def __init__(self):
        self.source = None
        self.after = None
        self.play_kwargs = None

    def is_playing(self):
        return self.source is not None

    def play(self, source, after=None, **kwargs):
        self.source = source
        self.after = after
        self.play_kwargs = kwargs

    def stop(self):
        source, self.source = self.source, None
        if source:
            source.cleanup()
        if self.after:
            callback, self.after = self.after, None
            callback(None)


def test_controller_starts_only_after_audio_arrives():
    voice = FakeVoiceClient()
    controller = DiscordPlaybackController(voice, prebuffer_ms=0)
    assert not voice.is_playing()
    controller.feed(chunk_20ms())
    assert voice.is_playing()
    controller.clear()
    assert not voice.is_playing()


def test_controller_uses_resilient_speech_encoder_settings():
    voice = FakeVoiceClient()
    controller = DiscordPlaybackController(
        voice,
        prebuffer_ms=0,
        bitrate_kbps=64,
        expected_packet_loss=0.30,
    )

    controller.feed(chunk_20ms())

    assert voice.play_kwargs == {
        "application": "voip",
        "bitrate": 64,
        "fec": True,
        "expected_packet_loss": 0.30,
        "signal_type": "voice",
    }


def test_controller_waits_for_prebuffer_before_starting():
    voice = FakeVoiceClient()
    # ratecv primes its filter on the first chunk, so two 20 ms feeds convert
    # to slightly under 40 ms of output; threshold accordingly.
    controller = DiscordPlaybackController(voice, prebuffer_ms=30)

    controller.feed(chunk_20ms())
    assert not voice.is_playing()
    controller.feed(chunk_20ms())
    assert voice.is_playing()


def test_controller_starts_short_response_on_response_end():
    voice = FakeVoiceClient()
    controller = DiscordPlaybackController(voice, prebuffer_ms=10_000)

    controller.feed(chunk_20ms())
    assert not voice.is_playing()
    controller.mark_response_end()
    assert voice.is_playing()
