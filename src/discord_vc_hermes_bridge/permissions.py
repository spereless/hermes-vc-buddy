from __future__ import annotations

from dataclasses import dataclass, field

from .config import BridgeConfig


@dataclass(frozen=True)
class DiscordContext:
    guild_id: int | None
    text_channel_id: int | None
    user_id: int
    role_ids: set[int] = field(default_factory=set)


def _allowed(value: int | None, allowlist: set[int]) -> bool:
    return not allowlist or (value is not None and value in allowlist)


def is_authorized(context: DiscordContext, config: BridgeConfig) -> bool:
    """Return whether a Discord actor/context may control the bridge."""
    if not _allowed(context.guild_id, config.allowed_guild_ids):
        return False
    if not _allowed(context.text_channel_id, config.allowed_text_channel_ids):
        return False
    if config.allowed_user_ids and context.user_id not in config.allowed_user_ids:
        return False
    if config.allowed_role_ids and not (context.role_ids & config.allowed_role_ids):
        return False
    return True
