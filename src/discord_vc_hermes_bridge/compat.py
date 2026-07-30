from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def _is_self_rtp_packet(packet_data: bytes, voice_client) -> bool:
    """Discord can loop the bot's outbound RTP back to the receive socket."""
    from discord.ext.voice_recv import rtp

    if rtp.is_rtcp(packet_data):
        return False
    packet = rtp.decode_rtp(packet_data)
    own_ssrc = getattr(voice_client, "ssrc", None)
    if own_ssrc is not None and packet.ssrc == int(own_ssrc):
        return True
    bot_id = getattr(getattr(getattr(voice_client, "guild", None), "me", None), "id", None)
    mapped_id = getattr(voice_client, "_ssrc_to_id", {}).get(packet.ssrc)
    return bot_id is not None and mapped_id == bot_id


def install_dave_receive_compat() -> bool:
    """Keep receive alive while Discord's DAVE sender mapping settles.

    Upstream voice-recv PR #58 decrypts DAVE frames but its first packet can
    arrive before SSRC->user mapping is available. That one encrypted payload
    raises OpusError and otherwise kills PacketRouter permanently. Drop only
    those undecodable packets so subsequent mapped packets can be DAVE-
    decrypted normally. Remove this shim once upstream PRs #57/#58 ship.
    """

    from discord.ext.voice_recv.opus import PacketDecoder
    from discord.ext.voice_recv.reader import AudioReader
    from discord.opus import OpusError

    changed = False
    if not getattr(PacketDecoder, "_hermes_dave_compat", False):
        original = PacketDecoder._decode_packet

        def safe_decode(self, packet):
            try:
                return original(self, packet)
            except OpusError as exc:
                logger.debug("Dropping undecodable pre-DAVE-map Opus packet: %s", exc)
                return packet, b""

        PacketDecoder._decode_packet = safe_decode
        PacketDecoder._hermes_dave_compat = True
        changed = True

    if not getattr(AudioReader, "_hermes_self_rtp_compat", False):
        original_callback = AudioReader.callback

        def safe_callback(self, packet_data):
            try:
                if _is_self_rtp_packet(packet_data, self.voice_client):
                    return
            except Exception:
                pass
            return original_callback(self, packet_data)

        AudioReader.callback = safe_callback
        AudioReader._hermes_self_rtp_compat = True
        changed = True

    return changed
