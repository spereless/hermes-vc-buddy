from __future__ import annotations

import logging
from pathlib import Path

from dotenv import load_dotenv

from .bot import run_bot
from .config import BridgeConfig

logger = logging.getLogger(__name__)


class RecoverableVoiceNoiseFilter(logging.Filter):
    """Hide known packet-level noise while preserving real voice failures."""

    _suppressed = ("CryptoError decoding packet data",)

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        return not any(text in message for text in self._suppressed)


def configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("faster_whisper").setLevel(logging.WARNING)
    logging.getLogger("ctranslate2").setLevel(logging.WARNING)
    reader_logger = logging.getLogger("discord.ext.voice_recv.reader")
    reader_logger.setLevel(logging.WARNING)
    reader_logger.addFilter(RecoverableVoiceNoiseFilter())
    logging.getLogger("discord.ext.voice_recv.gateway").setLevel(logging.WARNING)


def main() -> None:
    """CLI entrypoint for the Discord VC Hermes bridge."""
    configure_logging()
    load_dotenv()
    load_dotenv(Path.home() / ".hermes/keys.env", override=False)
    config = BridgeConfig.from_env()
    logger.info(
        "Starting Hermes VC Buddy: guild_allowlist=%s text_channel_allowlist=%s voice_first=%s",
        bool(config.allowed_guild_ids),
        bool(config.allowed_text_channel_ids),
        config.voice_first,
    )
    run_bot(config)


if __name__ == "__main__":
    main()
