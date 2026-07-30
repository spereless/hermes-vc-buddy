import logging

from discord_vc_hermes_bridge.__main__ import RecoverableVoiceNoiseFilter


def record(message: str) -> logging.LogRecord:
    return logging.LogRecord("test", logging.ERROR, __file__, 1, message, (), None)


def test_voice_noise_filter_suppresses_only_known_recoverable_crypto_noise():
    filter_ = RecoverableVoiceNoiseFilter()
    assert not filter_.filter(record("CryptoError decoding packet data"))
    assert filter_.filter(record("Realtime API authentication failed"))
