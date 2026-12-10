from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import discord
from discord import app_commands

from pi.profiles import PakClanProfile, PRODUCTION_PAK_CLANS, PRODUCTION_PROFILE

from ..config import DEFAULT_CLAN_NAME, DEFAULT_CLAN_TAG
from ..fwastats import normalize_tag

PAK_CLAN_CHOICES: list[app_commands.Choice[str]] = [
    app_commands.Choice(name=f"{c.clan_name} ({c.clan_tag})", value=c.clan_tag)
    for c in PRODUCTION_PAK_CLANS
]


@dataclass(frozen=True, slots=True)
class ClanResolution:
    """Result of resolving a target PAK clan from explicit option or channel category."""

    allowed: bool
    clan_tag: str | None = None
    clan_name: str | None = None
    ambiguous: bool = False
    clans: tuple[PakClanProfile, ...] = ()
    error_message: str | None = None


def get_owner_user_ids(bot: Any) -> frozenset[int]:
    """Return configured owner user IDs (always includes profile owner even if Pi is disabled)."""
    getter = getattr(bot, "get_owner_user_ids", None)
    if callable(getter):
        return frozenset(getter() or ())
    cfg_owners = getattr(getattr(bot, "config", None), "owner_user_ids", None)
    if cfg_owners:
        return frozenset(cfg_owners)
    pi_owners = getattr(getattr(bot, "pi_config", None), "owner_user_ids", None)
    if pi_owners:
        return frozenset(pi_owners)
    return PRODUCTION_PROFILE.pi.owner_user_ids


def is_bot_owner(bot: Any, user: Any) -> bool:
    user_id = getattr(user, "id", None)
    return isinstance(user_id, int) and user_id in get_owner_user_ids(bot)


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


def get_pak_clans_for_bot(bot: Any, guild_id: int | None) -> tuple[PakClanProfile, ...]:
    """Return managed PAK clans configured on the bot, or single-guild fallback."""
    getter = getattr(bot, "get_pak_clans", None)
    if callable(getter):
        clans = tuple(getter() or ())
        if clans:
            return clans
    allowed, tag, name = resolve_guild_clan_config(bot, guild_id)
    if allowed:
        return (PakClanProfile(clan_tag=tag, clan_name=name, category_id=None),)
    return ()


def get_authoritative_guild_id(bot: Any, guild_id: int | None) -> int | None:
    """Return the authoritative PAK management guild ID (falls back to guild_id for legacy bots)."""
    getter = getattr(bot, "get_pak_management_guild_id", None)
    if callable(getter):
        mgmt_gid = getter()
        if mgmt_gid is not None:
            return mgmt_gid
    return guild_id


def is_management_guild(bot: Any, guild_id: int | None) -> bool:
    """Return True only if guild_id is the authoritative PAK management server."""
    if guild_id is None:
        return False
    getter = getattr(bot, "get_pak_management_guild_id", None)
    if callable(getter):
        mgmt_gid = getter()
        if mgmt_gid is not None:
            return guild_id == mgmt_gid
    return resolve_guild_clan_config(bot, guild_id)[0]


def _extract_category_id(channel: Any) -> int | None:
    if channel is None:
        return None
    cat_id = getattr(channel, "category_id", None)
    if isinstance(cat_id, int) and cat_id > 0:
        return cat_id
    parent = getattr(channel, "parent", None)
    if parent is not None:
        parent_cat = getattr(parent, "category_id", None)
        if isinstance(parent_cat, int) and parent_cat > 0:
            return parent_cat
    return None


def resolve_clan_target(
    bot: Any,
    guild_id: int | None,
    *,
    channel: Any = None,
    explicit_clan: str | None = None,
) -> ClanResolution:
    """Resolve target clan: explicit option > channel/thread category > single clan > ambiguous."""
    allowed, fallback_tag, fallback_name = resolve_guild_clan_config(bot, guild_id)
    if not allowed:
        return ClanResolution(allowed=False, error_message="This server is not configured for PAK.")

    clans = get_pak_clans_for_bot(bot, guild_id)
    if not clans:
        clans = (PakClanProfile(clan_tag=fallback_tag, clan_name=fallback_name),)

    if explicit_clan is not None and explicit_clan.strip():
        raw = explicit_clan.strip()
        try:
            norm = normalize_tag(raw)
        except ValueError:
            norm = ""
        for clan in clans:
            if norm and normalize_tag(clan.clan_tag) == norm:
                return ClanResolution(
                    allowed=True,
                    clan_tag=clan.clan_tag,
                    clan_name=clan.clan_name,
                    clans=clans,
                )
            if clan.clan_name.lower() == raw.lower():
                return ClanResolution(
                    allowed=True,
                    clan_tag=clan.clan_tag,
                    clan_name=clan.clan_name,
                    clans=clans,
                )
        return ClanResolution(
            allowed=True,
            clans=clans,
            error_message=f"Unknown clan `{raw}`. Choose Pak, The Originals, or The Order.",
        )

    cat_id = _extract_category_id(channel)
    if cat_id is not None:
        for clan in clans:
            if clan.category_id is not None and clan.category_id == cat_id:
                return ClanResolution(
                    allowed=True,
                    clan_tag=clan.clan_tag,
                    clan_name=clan.clan_name,
                    clans=clans,
                )

    if len(clans) == 1:
        return ClanResolution(
            allowed=True,
            clan_tag=clans[0].clan_tag,
            clan_name=clans[0].clan_name,
            clans=clans,
        )

    return ClanResolution(allowed=True, ambiguous=True, clans=clans)


class ClanSelectView(discord.ui.View):
    """Simple 3-button clan selector shown when a read command is run in an ambiguous channel."""

    def __init__(
        self,
        *,
        author_id: int,
        clans: tuple[PakClanProfile, ...],
        on_select: Callable[[discord.Interaction, PakClanProfile], Awaitable[None]],
    ) -> None:
        super().__init__(timeout=120)
        self.author_id = author_id
        self.on_select = on_select
        for clan in clans:
            btn = discord.ui.Button(
                label=clan.clan_name,
                style=discord.ButtonStyle.primary,
            )
            btn.callback = self._make_callback(clan)
            self.add_item(btn)

    def _make_callback(
        self, clan: PakClanProfile
    ) -> Callable[[discord.Interaction], Awaitable[None]]:
        async def _cb(interaction: discord.Interaction) -> None:
            if interaction.user.id != self.author_id and not is_bot_owner(interaction.client, interaction.user):
                await interaction.response.send_message(
                    "Only the person who ran this command can select the clan.",
                    ephemeral=True,
                )
                return
            for item in self.children:
                if hasattr(item, "disabled"):
                    item.disabled = True  # type: ignore[attr-defined]
            await self.on_select(interaction, clan)

        return _cb
