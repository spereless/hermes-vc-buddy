from __future__ import annotations

import audioop
import logging
import queue
import threading
import time
from typing import Any

import discord

logger = logging.getLogger(__name__)


DISCORD_RATE = 48_000
DISCORD_CHANNELS = 2
SAMPLE_WIDTH = 2
DISCORD_FRAME_BYTES = 3_840  # 20 ms of 48 kHz stereo s16le
_BYTES_PER_MS = DISCORD_RATE * DISCORD_CHANNELS * SAMPLE_WIDTH // 1000
_SILENCE_FRAME = b"\x00" * DISCORD_FRAME_BYTES


class DiscordPcmQueueSource(discord.AudioSource):
    """Finite streaming source converting Realtime PCM24 mono to Discord PCM.

    read() never blocks: mid-response underruns are bridged with full silence
    frames so the 20 ms playback cadence holds instead of bursting to catch up.
    The source ends once its response is marked complete and the buffer drains
    (plus a short grace window that lets a follow-up response reuse the same
    player), or if feeding stalls past idle_timeout. It is intentionally not a
    permanent silence generator: continuously transmitting silence makes some
    Discord receive stacks echo/process the bot's own encrypted packets.
    """

    def __init__(
        self,
        *,
        input_rate: int = 24_000,
        idle_timeout: float = 4.0,
        response_gap_grace: float = 3.0,
    ) -> None:
        self.input_rate = input_rate
        self.idle_timeout = idle_timeout
        self.response_gap_grace = response_gap_grace
        self._chunks: queue.Queue[bytes] = queue.Queue()
        self._buffer = bytearray()
        self._rate_state = None
        self._stopped = threading.Event()
        self._fed_bytes = 0
        self._played_bytes = 0
        self._last_feed_at = time.monotonic()
        self._drained_at: float | None = None
        self._response_ended = False
        self._underrun_silence_ms = 0

    def is_opus(self) -> bool:
        return False

    def feed(self, pcm_mono_s16le: bytes) -> None:
        if self._stopped.is_set() or not pcm_mono_s16le:
            return
        converted, self._rate_state = audioop.ratecv(
            pcm_mono_s16le,
            SAMPLE_WIDTH,
            1,
            self.input_rate,
            DISCORD_RATE,
            self._rate_state,
        )
        stereo = audioop.tostereo(converted, SAMPLE_WIDTH, 1.0, 1.0)
        if stereo:
            self._fed_bytes += len(stereo)
            self._chunks.put(stereo)
        self._response_ended = False
        self._drained_at = None
        self._last_feed_at = time.monotonic()

    def mark_response_end(self) -> None:
        self._response_ended = True

    def read(self) -> bytes:
        if self._stopped.is_set():
            return b""
        while len(self._buffer) < DISCORD_FRAME_BYTES:
            try:
                self._buffer.extend(self._chunks.get_nowait())
            except queue.Empty:
                break
        if len(self._buffer) >= DISCORD_FRAME_BYTES:
            frame = bytes(self._buffer[:DISCORD_FRAME_BYTES])
            del self._buffer[:DISCORD_FRAME_BYTES]
            self._played_bytes += DISCORD_FRAME_BYTES
            self._drained_at = None
            return frame
        now = time.monotonic()
        stalled = now - self._last_feed_at >= self.idle_timeout
        if self._response_ended or stalled:
            if self._buffer:
                real = len(self._buffer)
                frame = bytes(self._buffer) + b"\x00" * (DISCORD_FRAME_BYTES - real)
                self._buffer.clear()
                self._played_bytes += real
                return frame
            if not self._response_ended:
                return b""
            if self._drained_at is None:
                self._drained_at = now
            if now - self._drained_at >= self.response_gap_grace:
                return b""
            # Grace bridging between responses: expected silence, not underrun.
            return _SILENCE_FRAME
        # Silence filler is not model audio: it keeps the RTP cadence but must
        # not advance played_ms, which reports how much model audio was heard.
        self._underrun_silence_ms += 20
        return _SILENCE_FRAME

    def clear(self) -> None:
        self._stopped.set()
        self._buffer.clear()
        while True:
            try:
                self._chunks.get_nowait()
            except queue.Empty:
                break
        self._rate_state = None

    def cleanup(self) -> None:
        self.clear()

    @property
    def stopped(self) -> bool:
        return self._stopped.is_set()

    @property
    def fed_ms(self) -> int:
        return int(self._fed_bytes / _BYTES_PER_MS)

    @property
    def underrun_silence_ms(self) -> int:
        return self._underrun_silence_ms

    @property
    def played_ms(self) -> int:
        return int(self._played_bytes / _BYTES_PER_MS)


class DiscordPlaybackController:
    """Start a finite Discord player once enough Realtime audio is buffered.

    Prebuffering a few hundred ms before starting absorbs delta jitter so long
    responses play smoothly; mark_response_end() flushes short responses that
    never reach the threshold.
    """

    def __init__(
        self,
        voice_client: Any,
        *,
        input_rate: int = 24_000,
        prebuffer_ms: int = 400,
        bitrate_kbps: int = 64,
        expected_packet_loss: float = 0.30,
    ) -> None:
        self.voice_client = voice_client
        self.input_rate = input_rate
        self.prebuffer_ms = max(0, prebuffer_ms)
        self.bitrate_kbps = max(16, min(512, bitrate_kbps))
        self.expected_packet_loss = max(0.01, min(1.0, expected_packet_loss))
        self._source: DiscordPcmQueueSource | None = None
        self._started = False
        self._lock = threading.Lock()

    def feed(self, pcm_mono_s16le: bytes) -> None:
        if not pcm_mono_s16le:
            return
        with self._lock:
            source = self._source
            if source is None or source.stopped or (self._started and not self.voice_client.is_playing()):
                source = DiscordPcmQueueSource(input_rate=self.input_rate)
                self._source = source
                self._started = False
                logger.info("discord_playback_source_created first_pcm_bytes=%s", len(pcm_mono_s16le))
            source.feed(pcm_mono_s16le)
            self._maybe_start_locked(source)

    def mark_response_end(self) -> None:
        with self._lock:
            source = self._source
            if source is None or source.stopped:
                return
            source.mark_response_end()
            self._maybe_start_locked(source, force=True)

    def _maybe_start_locked(self, source: DiscordPcmQueueSource, force: bool = False) -> None:
        if self._started:
            return
        if not force and source.fed_ms < self.prebuffer_ms:
            return
        self._started = True

        def after(error: Exception | None) -> None:
            if error:
                logger.error("discord_playback_failed: %s", error)
            else:
                logger.info(
                    "discord_playback_finished played_ms=%s underrun_silence_ms=%s",
                    source.played_ms,
                    source.underrun_silence_ms,
                )
            with self._lock:
                if self._source is source:
                    self._source = None
                    self._started = False

        logger.info(
            "discord_playback_started prebuffered_ms=%s bitrate_kbps=%s expected_packet_loss=%.2f",
            source.fed_ms,
            self.bitrate_kbps,
            self.expected_packet_loss,
        )
        self.voice_client.play(
            source,
            after=after,
            application="voip",
            bitrate=self.bitrate_kbps,
            fec=True,
            expected_packet_loss=self.expected_packet_loss,
            signal_type="voice",
        )

    def clear(self) -> None:
        with self._lock:
            source = self._source
            self._source = None
            self._started = False
        if source is not None:
            source.clear()
        if self.voice_client.is_playing():
            self.voice_client.stop()

    def cleanup(self) -> None:
        self.clear()

    @property
    def played_ms(self) -> int:
        source = self._source
        return source.played_ms if source is not None else 0

    @property
    def active(self) -> bool:
        return self._source is not None and self.voice_client.is_playing()
