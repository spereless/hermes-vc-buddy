from __future__ import annotations

import threading

import pytest

from discord_vc_hermes_bridge.voice import (
    EnergyVad,
    TranscriptCommand,
    VoiceCommandPipeline,
    VoiceFrame,
    WakePhraseDetector,
)


class RecordingStt:
    def __init__(self, transcripts: list[str]):
        self.transcripts = transcripts
        self.calls: list[bytes] = []

    def transcribe(self, pcm: bytes, *, sample_rate: int, channels: int, sample_width: int) -> str:
        self.calls.append(pcm)
        return self.transcripts.pop(0)


def frame(user_id: int, pcm: bytes, *, username: str = "sam", is_speech: bool | None = None) -> VoiceFrame:
    return VoiceFrame(
        user_id=user_id,
        username=username,
        pcm=pcm,
        sample_rate=48_000,
        channels=2,
        sample_width=2,
        is_speech=is_speech,
    )


def speech_bytes(samples: int = 960) -> bytes:
    return (b"\x10\x00" * samples)


def silence_bytes(samples: int = 960) -> bytes:
    return b"\x00\x00" * samples


def test_energy_vad_ignores_silent_pcm_and_detects_speech():
    vad = EnergyVad(threshold=1)

    assert vad.is_speech(silence_bytes()) is False
    assert vad.is_speech(speech_bytes()) is True


def test_pipeline_ignores_non_wake_transcripts():
    pipeline = VoiceCommandPipeline(
        stt=RecordingStt(["can you hear me"]),
        wake_detector=WakePhraseDetector("hey hermes"),
        vad=EnergyVad(threshold=1),
        silence_frames_to_close=1,
    )

    emitted = pipeline.accept_frame(frame(123, speech_bytes()))
    emitted += pipeline.accept_frame(frame(123, silence_bytes()))

    assert emitted == []


def test_pipeline_skips_too_short_live_noise_before_stt():
    stt = RecordingStt(["hey hermes should not run"])
    pipeline = VoiceCommandPipeline(
        stt=stt,
        vad=EnergyVad(threshold=1),
        silence_frames_to_close=1,
        min_utterance_ms=600,
    )

    pipeline.accept_frame(frame(123, speech_bytes()))
    emitted = pipeline.accept_frame(frame(123, silence_bytes()))

    assert emitted == []
    assert stt.calls == []


def test_pipeline_emits_wake_phrase_command_with_speaker_attribution():
    pipeline = VoiceCommandPipeline(
        stt=RecordingStt(["hey hermes what time is it"]),
        wake_detector=WakePhraseDetector("hey hermes"),
        vad=EnergyVad(threshold=1),
        silence_frames_to_close=1,
    )

    emitted = pipeline.accept_frame(frame(123, speech_bytes(), username="test-user"))
    emitted += pipeline.accept_frame(frame(123, silence_bytes(), username="test-user"))

    assert len(emitted) == 1
    command = emitted[0]
    assert command.user_id == 123
    assert command.username == "test-user"
    assert command.transcript == "hey hermes what time is it"
    assert command.command_text == "what time is it"
    # Segments stay contiguous: the closing silence frame is part of the audio.
    assert command.pcm == speech_bytes() + silence_bytes()
    assert command.sample_rate == 48_000
    assert command.channels == 2


def test_wake_phrase_accepts_whisper_punctuation_and_accent():
    detector = WakePhraseDetector("hey hermes")

    assert detector.extract_command("Hey, Hermes, what time is it?") == "what time is it"
    assert detector.extract_command("Hey Hermès — say hello") == "say hello"


def test_wake_phrase_accepts_fuzzy_two_word_misrecognition_only_at_start():
    detector = WakePhraseDetector("hey hermes")

    assert detector.extract_command("Hey Herman what time is it") == "what time is it"
    assert detector.extract_command("Hay Herman check TENDIES") == "check tendies"


def test_wake_phrase_rejects_missing_or_embedded_wake_words():
    detector = WakePhraseDetector("hey hermes")

    assert detector.extract_command("Hey what time is it") is None
    assert detector.extract_command("background conversation hey Hermes check TENDIES") is None
    assert detector.extract_command("background audio Herman what time is it") is None
    assert detector.extract_command("Hermes what time is it") is None
    assert detector.extract_command("they heard this market update") is None


def test_single_word_hermes_wake_phrase_accepts_name_only_at_start():
    detector = WakePhraseDetector("hermes")

    assert detector.extract_command("Hermes, what time is it?") == "what time is it"
    assert detector.extract_command("Hermès — review this") == "review this"
    assert detector.extract_command("Herman check the link") == "check the link"
    assert detector.extract_command("Hey Hermes what time is it") is None
    assert detector.extract_command("background conversation Hermes what time is it") is None


def loud_bytes(samples: int = 960) -> bytes:
    return b"\x00\x10" * samples


def test_energy_vad_handles_odd_length_pcm():
    vad = EnergyVad(threshold=1)

    assert vad.is_speech(speech_bytes() + b"\x10") is True


def test_pipeline_keeps_quiet_frames_inside_open_segment():
    stt = RecordingStt(["hey hermes ok"])
    pipeline = VoiceCommandPipeline(
        stt=stt,
        wake_detector=WakePhraseDetector("hey hermes"),
        vad=EnergyVad(threshold=1),
        silence_frames_to_close=2,
    )

    quiet = silence_bytes()
    emitted = pipeline.accept_frame(frame(1, speech_bytes()))
    emitted += pipeline.accept_frame(frame(1, quiet))
    emitted += pipeline.accept_frame(frame(1, speech_bytes()))
    emitted += pipeline.accept_frame(frame(1, quiet))
    emitted += pipeline.accept_frame(frame(1, quiet))

    assert len(emitted) == 1
    assert stt.calls[0] == speech_bytes() + quiet + speech_bytes() + quiet + quiet


def test_pipeline_prepends_pre_roll_before_first_speech_frame():
    stt = RecordingStt(["hey hermes ok"])
    pipeline = VoiceCommandPipeline(
        stt=stt,
        wake_detector=WakePhraseDetector("hey hermes"),
        vad=EnergyVad(threshold=100),
        silence_frames_to_close=1,
        pre_roll_frames=2,
    )

    quiet_one = b"\x01\x00" * 960
    quiet_two = b"\x02\x00" * 960
    quiet_three = b"\x03\x00" * 960
    emitted = pipeline.accept_frame(frame(1, quiet_one))
    emitted += pipeline.accept_frame(frame(1, quiet_two))
    emitted += pipeline.accept_frame(frame(1, quiet_three))
    emitted += pipeline.accept_frame(frame(1, loud_bytes()))
    emitted += pipeline.accept_frame(frame(1, silence_bytes()))

    assert len(emitted) == 1
    assert stt.calls[0] == quiet_two + quiet_three + loud_bytes() + silence_bytes()


def test_close_stale_buffers_on_wall_clock_gap():
    stt = RecordingStt(["hey hermes ok"])
    pipeline = VoiceCommandPipeline(
        stt=stt,
        wake_detector=WakePhraseDetector("hey hermes"),
        vad=EnergyVad(threshold=1),
        silence_frames_to_close=5,
        stale_after_seconds=0.1,
    )

    assert pipeline.accept_frame(frame(1, speech_bytes()), now=10.0) == []
    assert pipeline.close_stale(now=10.05) == []
    segments = pipeline.close_stale(now=10.2)

    assert len(segments) == 1
    emitted = pipeline.transcribe_segment(segments[0])
    assert len(emitted) == 1
    assert emitted[0].command_text == "ok"


def test_stale_window_default_tolerates_delivery_jitter():
    # A mid-utterance RTP delivery gap must not split a command in two: the
    # wall-clock close window defaults well above the in-band silence window.
    pipeline = VoiceCommandPipeline(
        stt=RecordingStt([]),
        vad=EnergyVad(threshold=1),
        silence_frames_to_close=30,  # 600 ms in-band
    )
    assert pipeline.stale_seconds == 1.5

    pipeline_long = VoiceCommandPipeline(
        stt=RecordingStt([]),
        vad=EnergyVad(threshold=1),
        silence_frames_to_close=100,  # 2 s in-band
    )
    assert pipeline_long.stale_seconds == 5.0


def test_pre_roll_drops_stale_audio():
    stt = RecordingStt(["hey hermes ok"])
    pipeline = VoiceCommandPipeline(
        stt=stt,
        wake_detector=WakePhraseDetector("hey hermes"),
        vad=EnergyVad(threshold=100),
        silence_frames_to_close=1,
        pre_roll_frames=4,
    )

    old_quiet = b"\x01\x00" * 960
    recent_quiet = b"\x02\x00" * 960
    pipeline.accept_frame(frame(1, old_quiet), now=10.0)
    pipeline.accept_frame(frame(1, recent_quiet), now=15.0)
    pipeline.accept_frame(frame(1, loud_bytes()), now=15.02)
    emitted = pipeline.accept_frame(frame(1, silence_bytes()), now=15.04)

    assert len(emitted) == 1
    assert stt.calls[0] == recent_quiet + loud_bytes() + silence_bytes()


def test_pipeline_trusts_precomputed_frame_vad():
    stt = RecordingStt(["hey hermes ok"])
    pipeline = VoiceCommandPipeline(
        stt=stt,
        wake_detector=WakePhraseDetector("hey hermes"),
        vad=EnergyVad(threshold=1),
        silence_frames_to_close=1,
    )

    quiet_speech = frame(1, silence_bytes(), is_speech=True)
    quiet_end = frame(1, silence_bytes(), is_speech=False)
    emitted = pipeline.accept_frame(quiet_speech)
    emitted += pipeline.accept_frame(quiet_end)

    assert len(emitted) == 1
    assert stt.calls[0] == silence_bytes() + silence_bytes()

    loud_but_flagged_silent = frame(2, speech_bytes(), is_speech=False)
    assert pipeline.accept_frame(loud_but_flagged_silent) == []
    assert len(stt.calls) == 1


def test_pipeline_force_closes_oversized_buffer_instead_of_dropping():
    stt = RecordingStt(["hey hermes ok"])
    pipeline = VoiceCommandPipeline(
        stt=stt,
        wake_detector=WakePhraseDetector("hey hermes"),
        vad=EnergyVad(threshold=1),
        silence_frames_to_close=5,
        max_buffer_bytes=3_000,
    )

    emitted = pipeline.accept_frame(frame(1, speech_bytes()))
    emitted += pipeline.accept_frame(frame(1, speech_bytes()))

    assert len(emitted) == 1
    assert stt.calls[0] == speech_bytes() + speech_bytes()


def test_pipeline_ignores_frames_from_unauthorized_users():
    stt = RecordingStt(["hey hermes ok"])
    pipeline = VoiceCommandPipeline(
        stt=stt,
        wake_detector=WakePhraseDetector("hey hermes"),
        vad=EnergyVad(threshold=1),
        silence_frames_to_close=1,
        allowed_user_ids={123},
    )

    assert pipeline.accept_frame(frame(999, speech_bytes())) == []
    assert pipeline.accept_frame(frame(999, silence_bytes())) == []
    assert stt.calls == []

    emitted = pipeline.accept_frame(frame(123, speech_bytes()))
    emitted += pipeline.accept_frame(frame(123, silence_bytes()))
    assert len(emitted) == 1
    assert emitted[0].user_id == 123


def test_sink_filters_unauthorized_users_and_transcribes_off_thread():
    pytest.importorskip("discord.ext.voice_recv")
    from discord_vc_hermes_bridge.voice import build_discord_voice_sink

    class FakeUser:
        def __init__(self, user_id: int):
            self.id = user_id
            self.display_name = f"user-{user_id}"

    class FakeData:
        def __init__(self, pcm: bytes):
            self.pcm = pcm

    stt = RecordingStt(["hey hermes ping"])
    pipeline = VoiceCommandPipeline(
        stt=stt,
        wake_detector=WakePhraseDetector("hey hermes"),
        vad=EnergyVad(threshold=1),
        silence_frames_to_close=1,
    )
    commands = []
    done = threading.Event()

    def on_command(command: TranscriptCommand) -> None:
        commands.append(command)
        done.set()

    sink = build_discord_voice_sink(pipeline, on_command, allowed_user_ids={123})
    try:
        sink.write(FakeUser(999), FakeData(speech_bytes()))
        sink.write(FakeUser(999), FakeData(silence_bytes()))
        assert not done.wait(0.5)
        assert stt.calls == []

        sink.write(FakeUser(123), FakeData(speech_bytes()))
        sink.write(FakeUser(123), FakeData(silence_bytes()))
        assert done.wait(2.0)
        assert commands[0].user_id == 123
        assert commands[0].command_text == "ping"
    finally:
        sink.cleanup()


def test_sink_discards_audio_while_playback_capture_is_disabled():
    pytest.importorskip("discord.ext.voice_recv")
    from discord_vc_hermes_bridge.voice import build_discord_voice_sink

    class FakeUser:
        id = 123
        display_name = "test-user"

    class FakeData:
        def __init__(self, pcm: bytes):
            self.pcm = pcm

    enabled = False
    stt = RecordingStt(["hey hermes ping"])
    pipeline = VoiceCommandPipeline(
        stt=stt,
        wake_detector=WakePhraseDetector("hey hermes"),
        vad=EnergyVad(threshold=1),
        silence_frames_to_close=1,
    )
    commands = []
    done = threading.Event()
    sink = build_discord_voice_sink(
        pipeline,
        lambda command: (commands.append(command), done.set()),
        allowed_user_ids={123},
        capture_enabled=lambda: enabled,
    )
    try:
        sink.write(FakeUser(), FakeData(speech_bytes()))
        sink.write(FakeUser(), FakeData(silence_bytes()))
        assert not done.wait(0.3)
        assert stt.calls == []

        enabled = True
        sink.write(FakeUser(), FakeData(speech_bytes()))
        sink.write(FakeUser(), FakeData(silence_bytes()))
        assert done.wait(2.0)
        assert commands[0].command_text == "ping"
    finally:
        sink.cleanup()


def test_pipeline_keeps_speakers_separated_until_silence():
    pipeline = VoiceCommandPipeline(
        stt=RecordingStt(["hey hermes first", "hey hermes second"]),
        wake_detector=WakePhraseDetector("hey hermes"),
        vad=EnergyVad(threshold=1),
        silence_frames_to_close=1,
    )

    emitted = []
    emitted += pipeline.accept_frame(frame(1, speech_bytes(), username="one"))
    emitted += pipeline.accept_frame(frame(2, speech_bytes(), username="two"))
    emitted += pipeline.accept_frame(frame(1, silence_bytes(), username="one"))
    emitted += pipeline.accept_frame(frame(2, silence_bytes(), username="two"))

    assert [command.user_id for command in emitted] == [1, 2]
    assert [command.command_text for command in emitted] == ["first", "second"]
