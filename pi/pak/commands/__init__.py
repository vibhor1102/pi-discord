from __future__ import annotations

from typing import Any

from ..config import DEFAULT_CLAN_NAME, DEFAULT_CLAN_TAG


def resolve_guild_clan_config(bot: Any, guild_id: int | None) -> tuple[bool, str, str]:
    """Return (allowed, clan_tag, clan_name) for a guild; fail closed if unconfigured."""
    getter = getattr(bot, "get_pak_guild_profile", None)
    if callable(getter):
        if guild_id is None:
            return False, DEFAULT_CLAN_TAG, DEFAULT_CLAN_NAME
        profile = getter(guild_id)
        if profile is None:
            return False, DEFAULT_CLAN_TAG, DEFAULT_CLAN_NAME
        return True, profile.clan_tag, profile.clan_name

    configured_gid = getattr(getattr(bot, "config", None), "discord_guild_id", None)
    if configured_gid is not None and guild_id != configured_gid:
        return False, DEFAULT_CLAN_TAG, DEFAULT_CLAN_NAME
    return True, DEFAULT_CLAN_TAG, DEFAULT_CLAN_NAME
