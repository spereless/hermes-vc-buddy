from __future__ import annotations

import audioop
import io
import logging
import queue
import re
import threading
import time
import unicodedata
import wave
from collections import deque
from dataclasses import dataclass, field

from typing import Protocol

logger = logging.getLogger(__name__)

DISCORD_PCM_SAMPLE_RATE = 48_000
DISCORD_PCM_CHANNELS = 2
DISCORD_PCM_SAMPLE_WIDTH = 2
DISCORD_FRAME_SECONDS = 0.02
PRE_ROLL_MAX_AGE_SECONDS = 1.0


@dataclass(frozen=True)
class VoiceFrame:
    """One decoded Discord PCM audio frame attributed to a speaker."""

    user_id: int
    username: str | None
    pcm: bytes
    sample_rate: int = DISCORD_PCM_SAMPLE_RATE
    channels: int = DISCORD_PCM_CHANNELS
    sample_width: int = DISCORD_PCM_SAMPLE_WIDTH
    # VAD decision computed once at capture time; None means "not computed yet".
    is_speech: bool | None = None


@dataclass(frozen=True)
class TranscriptCommand:
    """Wake-phrase command extracted from a spoken transcript."""

    user_id: int
    username: str | None
    transcript: str
    command_text: str
    pcm: bytes = b""
    sample_rate: int = DISCORD_PCM_SAMPLE_RATE
    channels: int = DISCORD_PCM_CHANNELS
    sample_width: int = DISCORD_PCM_SAMPLE_WIDTH


class SttProvider(Protocol):
    def transcribe(self, pcm: bytes, *, sample_rate: int, channels: int, sample_width: int) -> str:
        """Return transcript text for PCM audio."""


@dataclass(frozen=True)
class EnergyVad:
    """Small dependency-free VAD gate using PCM RMS energy.

    Discord delivers 16-bit PCM frames. This is intentionally simple for M2:
    it filters silence and keeps receive-side logic testable. A stronger VAD can
    replace this behind the same interface later.
    """

    threshold: int = 250

    def is_speech(self, pcm: bytes, *, sample_width: int = DISCORD_PCM_SAMPLE_WIDTH) -> bool:
        if not pcm:
            return False
        return _pcm_rms(pcm, sample_width=sample_width) >= self.threshold


@dataclass(frozen=True)
class WakePhraseDetector:
    wake_phrase: str = "hermes"

    def extract_command(self, transcript: str) -> str | None:
        normalized_transcript = _normalize(transcript)
        normalized_wake = _normalize(self.wake_phrase)
        if not normalized_transcript or not normalized_wake:
            return None

        # Wake gating is strict about position: the configured phrase or one of
        # its narrow STT aliases must begin the utterance. A single-word wake
        # phrase is intentionally supported when explicitly configured.
        match = re.match(rf"^{re.escape(normalized_wake)}\b[\s,.:;!?-]*", normalized_transcript)
        if match:
            return normalized_transcript[match.end() :].strip(" ,.:;!?-") or None

        words = normalized_transcript.split()
        wake_words = normalized_wake.split()
        if len(wake_words) == 1:
            name_aliases = {wake_words[0], "herman", "hermis", "hermies", "hermees", "ermes"}
            if len(words) >= 2 and words[0] in name_aliases:
                return " ".join(words[1:]).strip() or None
            return None
        if len(words) < len(wake_words) + 1 or len(wake_words) < 2:
            return None
        hey_aliases = {wake_words[0], "hay"}
        name_aliases = {wake_words[1], "herman", "hermis", "hermies", "hermees", "ermes"}
        if words[0] in hey_aliases and words[1] in name_aliases:
            return " ".join(words[2:]).strip() or None
        return None


@dataclass
class _SpeakerBuffer:
    username: str | None
    chunks: list[bytes] = field(default_factory=list)
    total_bytes: int = 0
    silent_frames: int = 0
    last_frame_at: float = 0.0
    sample_rate: int = DISCORD_PCM_SAMPLE_RATE
    channels: int = DISCORD_PCM_CHANNELS
    sample_width: int = DISCORD_PCM_SAMPLE_WIDTH

    def append_pcm(self, pcm: bytes) -> None:
        self.chunks.append(pcm)
        self.total_bytes += len(pcm)

    def append(self, frame: VoiceFrame) -> None:
        self.username = frame.username
        self.sample_rate = frame.sample_rate
        self.channels = frame.channels
        self.sample_width = frame.sample_width
        self.append_pcm(frame.pcm)
        self.silent_frames = 0

    def pcm(self) -> bytes:
        return b"".join(self.chunks)


@dataclass(frozen=True)
class VoiceSegment:
    """One closed per-speaker audio segment awaiting transcription."""

    user_id: int
    buffer: _SpeakerBuffer


@dataclass(frozen=True)
class _VoiceCaptureReset:
    user_id: int


class VoiceCommandPipeline:
    """Segments per-speaker Discord audio and emits wake-phrase commands.

    Segmentation (cheap, per-frame) and transcription (expensive, per-segment)
    are exposed separately so the live sink can run them on different threads;
    accept_frame() composes both for tests and simple callers.
    """

    def __init__(
        self,
        *,
        stt: SttProvider,
        wake_detector: WakePhraseDetector | None = None,
        vad: EnergyVad | None = None,
        silence_frames_to_close: int = 25,
        max_buffer_bytes: int = 48_000 * 2 * 2 * 20,
        pre_roll_frames: int = 12,
        allowed_user_ids: set[int] | None = None,
        stale_after_seconds: float | None = None,
        min_utterance_ms: int = 0,
    ) -> None:
        self.stt = stt
        self.wake_detector = wake_detector or WakePhraseDetector()
        self.vad = vad or EnergyVad()
        self.silence_frames_to_close = max(1, silence_frames_to_close)
        self.max_buffer_bytes = max_buffer_bytes
        self.pre_roll_frames = max(0, pre_roll_frames)
        self.allowed_user_ids = allowed_user_ids or set()
        self.min_utterance_ms = max(0, min_utterance_ms)
        # Discord stops sending RTP shortly after speech ends, so frame-count
        # endpointing alone can leave a segment open forever; close_stale()
        # backstops it against the wall clock. The window is deliberately much
        # wider than the in-band silence window: a transient RTP delivery gap
        # mid-utterance must not split one command into two segments.
        if stale_after_seconds is None:
            stale_after_seconds = max(1.5, 2.5 * self.silence_frames_to_close * DISCORD_FRAME_SECONDS)
        self.stale_seconds = stale_after_seconds
        self._buffers: dict[int, _SpeakerBuffer] = {}
        self._pre_roll: dict[int, deque[tuple[float, bytes]]] = {}

    def segment_frame(self, frame: VoiceFrame, now: float | None = None) -> list[VoiceSegment]:
        if self.allowed_user_ids and frame.user_id not in self.allowed_user_ids:
            return []
        if now is None:
            now = time.monotonic()
        speech = frame.is_speech
        if speech is None:
            speech = self.vad.is_speech(frame.pcm, sample_width=frame.sample_width)
        buffer = self._buffers.get(frame.user_id)
        if buffer is None:
            if not speech:
                if self.pre_roll_frames:
                    pre_roll = self._pre_roll.get(frame.user_id)
                    if pre_roll is None:
                        pre_roll = deque(maxlen=self.pre_roll_frames)
                        self._pre_roll[frame.user_id] = pre_roll
                    pre_roll.append((now, frame.pcm))
                return []
            buffer = _SpeakerBuffer(username=frame.username)
            for captured_at, pcm in self._pre_roll.pop(frame.user_id, ()):
                # Quiet frames captured before a long transmission gap belong
                # to old room tone, not this utterance's onset.
                if now - captured_at <= PRE_ROLL_MAX_AGE_SECONDS:
                    buffer.append_pcm(pcm)
            self._buffers[frame.user_id] = buffer
            buffer.append(frame)
            buffer.last_frame_at = now
            return []
        # Keep the open segment contiguous: quiet frames stay in the audio and
        # only advance the close counter, so Whisper hears natural speech.
        if speech:
            buffer.append(frame)
        else:
            buffer.append_pcm(frame.pcm)
            buffer.silent_frames += 1
        buffer.last_frame_at = now
        if not speech and buffer.silent_frames >= self.silence_frames_to_close:
            return [self._close(frame.user_id)]
        if buffer.total_bytes > self.max_buffer_bytes:
            logger.warning(
                "force_closing_oversized_voice_buffer user_id=%s bytes=%s",
                frame.user_id,
                buffer.total_bytes,
            )
            return [self._close(frame.user_id)]
        return []

    def close_stale(self, now: float | None = None) -> list[VoiceSegment]:
        if now is None:
            now = time.monotonic()
        segments: list[VoiceSegment] = []
        for user_id, buffer in list(self._buffers.items()):
            if now - buffer.last_frame_at >= self.stale_seconds:
                segments.append(self._close(user_id))
        return segments

    def accept_frame(self, frame: VoiceFrame, now: float | None = None) -> list[TranscriptCommand]:
        return [
            command
            for segment in self.segment_frame(frame, now=now)
            for command in self.transcribe_segment(segment)
        ]

    def flush(self) -> list[TranscriptCommand]:
        emitted: list[TranscriptCommand] = []
        for user_id in list(self._buffers):
            emitted.extend(self.transcribe_segment(self._close(user_id)))
        return emitted

    def discard_user(self, user_id: int) -> None:
        """Drop partial audio for a user without transcribing it."""
        self._buffers.pop(user_id, None)
        self._pre_roll.pop(user_id, None)

    def _close(self, user_id: int) -> VoiceSegment:
        return VoiceSegment(user_id=user_id, buffer=self._buffers.pop(user_id))

    def transcribe_segment(self, segment: VoiceSegment) -> list[TranscriptCommand]:
        user_id = segment.user_id
        buffer = segment.buffer
        pcm = buffer.pcm()
        if not pcm:
            return []
        audio_ms = int(len(pcm) / max(1, buffer.sample_rate * buffer.channels * buffer.sample_width) * 1000)
        if audio_ms < self.min_utterance_ms:
            logger.info(
                "stt_segment_skipped_short user_id=%s audio_ms=%s minimum_ms=%s",
                user_id,
                audio_ms,
                self.min_utterance_ms,
            )
            return []
        started = time.monotonic()
        transcript = self.stt.transcribe(
            pcm,
            sample_rate=buffer.sample_rate,
            channels=buffer.channels,
            sample_width=buffer.sample_width,
        ).strip()
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if not transcript:
            logger.info(
                "stt_transcription_done user_id=%s audio_ms=%s elapsed_ms=%s transcript_chars=0 wake=False",
                user_id,
                audio_ms,
                elapsed_ms,
            )
            return []
        command_text = self.wake_detector.extract_command(transcript)
        logger.info(
            "stt_transcription_done user_id=%s audio_ms=%s elapsed_ms=%s transcript_chars=%s wake=%s",
            user_id,
            audio_ms,
            elapsed_ms,
            len(transcript),
            command_text is not None,
        )
        if command_text is None:
            logger.info("ignored_non_wake_speech user_id=%s username=%s transcript_chars=%s", user_id, buffer.username, len(transcript))
            return []
        logger.info(
            "wake_phrase_command user_id=%s username=%s command_chars=%s transcript_chars=%s",
            user_id,
            buffer.username,
            len(command_text),
            len(transcript),
        )
        return [
            TranscriptCommand(
                user_id=user_id,
                username=buffer.username,
                transcript=transcript,
                command_text=command_text,
                pcm=pcm,
                sample_rate=buffer.sample_rate,
                channels=buffer.channels,
                sample_width=buffer.sample_width,
            )
        ]


class LoggingOnlySttProvider:
    """Safe placeholder STT provider for live M2 wiring.

    This keeps the receive/capture path active without pretending transcription
    works when no STT backend is configured. Set STT_PROVIDER=local_whisper after
    installing faster-whisper to get real transcripts.
    """

    def transcribe(self, pcm: bytes, *, sample_rate: int, channels: int, sample_width: int) -> str:
        logger.info(
            "captured_voice_segment bytes=%s sample_rate=%s channels=%s sample_width=%s stt_provider=log_only",
            len(pcm),
            sample_rate,
            channels,
            sample_width,
        )
        return ""


class LocalWhisperSttProvider:
    """Optional faster-whisper STT backend for 48kHz Discord PCM segments."""

    def __init__(
        self,
        model_name: str = "base",
        language: str = "en",
        hotwords: str = "Hermes",
        cpu_threads: int = 4,
    ) -> None:
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise RuntimeError("Install faster-whisper or use STT_PROVIDER=log_only") from exc
        # Playback capture is suppressed, so four inference threads improve
        # wake latency without competing with Discord encode/playback work.
        self.model = WhisperModel(model_name, device="cpu", compute_type="int8", cpu_threads=max(1, cpu_threads))
        self.language = language
        self.hotwords = hotwords.strip()

    def transcribe(self, pcm: bytes, *, sample_rate: int, channels: int, sample_width: int) -> str:
        wav = _pcm_to_wav_bytes(pcm, sample_rate=sample_rate, channels=channels, sample_width=sample_width)
        segments, _info = self.model.transcribe(
            io.BytesIO(wav),
            language=self.language,
            beam_size=5,
            temperature=0.0,
            condition_on_previous_text=False,
            vad_filter=True,
            vad_parameters={
                "threshold": 0.5,
                "min_speech_duration_ms": 250,
                "min_silence_duration_ms": 300,
                "speech_pad_ms": 200,
            },
            hotwords=self.hotwords or None,
        )
        return " ".join(segment.text.strip() for segment in segments).strip()


def build_stt_provider(
    provider: str = "log_only",
    *,
    model_name: str = "base",
    hotwords: str = "Hermes",
    cpu_threads: int = 4,
) -> SttProvider:
    normalized = provider.strip().lower()
    if normalized in {"", "log", "log_only", "none"}:
        return LoggingOnlySttProvider()
    if normalized in {"local", "local_whisper", "faster_whisper", "whisper"}:
        return LocalWhisperSttProvider(model_name=model_name, hotwords=hotwords, cpu_threads=cpu_threads)
    raise ValueError(f"Unsupported STT_PROVIDER: {provider}")


def build_discord_voice_sink(
    pipeline: VoiceCommandPipeline,
    on_command,
    on_speech_start=None,
    allowed_user_ids=None,
    capture_enabled=None,
    on_audio_activity=None,
):
    """Build a discord-ext-voice-recv sink that feeds the command pipeline.

    Segmentation and transcription run on separate threads so a Whisper pass
    never stalls frame intake (a stalled intake queue drops audio and breaks
    wake recognition). Imported lazily so unit tests can exercise the pipeline
    without Discord voice runtime imports.
    """

    from discord.ext import voice_recv

    frame_queue: queue.Queue[VoiceFrame | _VoiceCaptureReset | None] = queue.Queue(maxsize=500)
    segment_queue: queue.Queue[VoiceSegment | None] = queue.Queue(maxsize=32)
    speaking: dict[int, bool] = {}
    capture_suppressed: set[int] = set()

    def enqueue_segments(segments: list[VoiceSegment]) -> None:
        for segment in segments:
            try:
                segment_queue.put_nowait(segment)
            except queue.Full:
                logger.warning(
                    "Dropping voice segment: transcription queue full user_id=%s bytes=%s",
                    segment.user_id,
                    segment.buffer.total_bytes,
                )

    def segment_worker() -> None:
        while True:
            try:
                frame = frame_queue.get(timeout=0.1)
            except queue.Empty:
                enqueue_segments(pipeline.close_stale())
                continue
            if frame is None:
                try:
                    segment_queue.put_nowait(None)
                except queue.Full:
                    pass
                return
            if isinstance(frame, _VoiceCaptureReset):
                pipeline.discard_user(frame.user_id)
                continue
            try:
                segments = pipeline.segment_frame(frame)
                segments.extend(pipeline.close_stale())
            except Exception:
                logger.exception("voice segmentation failed user_id=%s", frame.user_id)
                continue
            enqueue_segments(segments)

    def stt_worker() -> None:
        while True:
            segment = segment_queue.get()
            if segment is None:
                return
            try:
                commands = pipeline.transcribe_segment(segment)
            except Exception:
                logger.exception("voice transcription failed user_id=%s", segment.user_id)
                continue
            for command in commands:
                on_command(command)

    threading.Thread(target=segment_worker, name="vc-voice-segmenter", daemon=True).start()
    threading.Thread(target=stt_worker, name="vc-voice-stt", daemon=True).start()

    def on_audio(user, data) -> None:
        if user is None:
            return
        pcm = getattr(data, "pcm", None)
        if not pcm:
            return
        user_id = int(user.id)
        if allowed_user_ids and user_id not in allowed_user_ids:
            return
        if capture_enabled is not None and not capture_enabled():
            if user_id not in capture_suppressed:
                capture_suppressed.add(user_id)
                try:
                    frame_queue.put_nowait(_VoiceCaptureReset(user_id))
                except queue.Full:
                    logger.warning("Could not reset voice capture during playback: frame queue full")
            speaking[user_id] = False
            return
        capture_suppressed.discard(user_id)
        username = getattr(user, "display_name", None) or getattr(user, "name", None)
        is_speech = pipeline.vad.is_speech(pcm)
        if is_speech and on_audio_activity is not None:
            on_audio_activity(user_id)
        if is_speech and not speaking.get(user_id, False) and on_speech_start is not None:
            on_speech_start(user_id, username)
        speaking[user_id] = is_speech
        frame = VoiceFrame(user_id=user_id, username=username, pcm=bytes(pcm), is_speech=is_speech)
        try:
            frame_queue.put_nowait(frame)
        except queue.Full:
            logger.warning("Dropping Discord voice frame: command queue full")

    class QueuedBasicSink(voice_recv.BasicSink):
        def cleanup(self) -> None:
            try:
                frame_queue.put_nowait(None)
            except queue.Full:
                pass

    return QueuedBasicSink(on_audio, decode=True)


def _pcm_to_wav_bytes(pcm: bytes, *, sample_rate: int, channels: int, sample_width: int) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(sample_width)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm)
    return buffer.getvalue()


def _pcm_rms(pcm: bytes, *, sample_width: int) -> int:
    if sample_width != 2:
        raise ValueError(f"Unsupported PCM sample_width for VAD: {sample_width}")
    usable_len = len(pcm) - (len(pcm) % sample_width)
    if usable_len <= 0:
        return 0
    return audioop.rms(pcm[:usable_len], sample_width)


def _normalize(text: str) -> str:
    # Whisper commonly emits punctuation between wake words ("Hey, Hermes")
    # and may preserve the accented spelling ("Hermès"). Fold both before
    # matching so punctuation does not defeat the wake gate.
    folded = unicodedata.normalize("NFKD", text.strip().lower())
    ascii_text = folded.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", " ", ascii_text).strip()
