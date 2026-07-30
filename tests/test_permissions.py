from discord_vc_hermes_bridge.config import BridgeConfig
from discord_vc_hermes_bridge.permissions import DiscordContext, is_authorized


def base_config(**overrides):
    values = dict(
        discord_bot_token="discord-token",

        allowed_guild_ids=set(),
        allowed_text_channel_ids=set(),
        allowed_user_ids=set(),
        allowed_role_ids=set(),
    )
    values.update(overrides)
    return BridgeConfig(**values)


def base_context(**overrides):
    values = dict(
        guild_id=1,
        text_channel_id=2,
        user_id=3,
        role_ids={4, 5},
    )
    values.update(overrides)
    return DiscordContext(**values)


def test_allows_when_allowlists_are_empty():
    assert is_authorized(base_context(), base_config()) is True


def test_denies_user_not_in_configured_allowed_users():
    config = base_config(allowed_user_ids={999})

    assert is_authorized(base_context(user_id=3), config) is False


def test_allows_user_with_allowed_role():
    config = base_config(allowed_role_ids={5})

    assert is_authorized(base_context(role_ids={4, 5}), config) is True


def test_denies_disallowed_guild():
    config = base_config(allowed_guild_ids={999})

    assert is_authorized(base_context(guild_id=1), config) is False


def test_denies_disallowed_text_channel():
    config = base_config(allowed_text_channel_ids={999})

    assert is_authorized(base_context(text_channel_id=2), config) is False
