import struct
from types import SimpleNamespace

from discord_vc_hermes_bridge.compat import _is_self_rtp_packet


def rtp_packet(ssrc: int) -> bytes:
    return bytes((0x80, 0x78)) + struct.pack("!HII", 1, 2, ssrc) + b"opus"


def test_self_rtp_is_dropped_by_outbound_ssrc():
    voice_client = SimpleNamespace(ssrc=1234, guild=None, _ssrc_to_id={})
    assert _is_self_rtp_packet(rtp_packet(1234), voice_client)
    assert not _is_self_rtp_packet(rtp_packet(4321), voice_client)


def test_self_rtp_is_dropped_by_bot_user_mapping():
    guild = SimpleNamespace(me=SimpleNamespace(id=99))
    voice_client = SimpleNamespace(ssrc=None, guild=guild, _ssrc_to_id={2222: 99})
    assert _is_self_rtp_packet(rtp_packet(2222), voice_client)