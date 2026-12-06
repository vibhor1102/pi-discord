from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import os

from pi.pak import settings as pak_settings


@dataclass(frozen=True, slots=True)
class PakClanProfile:
    """One managed PAK Clash of Clans clan and its optional shared-guild category."""

    clan_tag: str
    clan_name: str
    category_id: int | None = None


PRODUCTION_PAK_MANAGEMENT_GUILD_ID = 873498658946027552
PRODUCTION_PAK_CLANS: tuple[PakClanProfile, ...] = (
    PakClanProfile(clan_tag="#9J2YLC98", clan_name="Pak", category_id=873504563561394226),
    PakClanProfile(
        clan_tag="#2LCUU9YYU",
        clan_name="The Originals",
        category_id=1207650267697381427,
    ),
    PakClanProfile(
        clan_tag="#2QR0Q8QYL",
        clan_name="The Order",
        category_id=1203309544621608980,
    ),
)
DEFAULT_TEST_PAK_CLANS: tuple[PakClanProfile, ...] = (
    PakClanProfile(clan_tag="#9J2YLC98", clan_name="Pak", category_id=None),
    PakClanProfile(clan_tag="#2LCUU9YYU", clan_name="The Originals", category_id=None),
    PakClanProfile(clan_tag="#2QR0Q8QYL", clan_name="The Order", category_id=None),
)


@dataclass(frozen=True, slots=True)
class PakGuildProfile:
    """Per-guild PAK/Clash of Clans configuration."""

    guild_id: int
    clan_tag: str = pak_settings.DEFAULT_CLAN_TAG
    clan_name: str = pak_settings.DEFAULT_CLAN_NAME
    roster_watch_interval_seconds: int = pak_settings.ROSTER_WATCH_INTERVAL_SECONDS


@dataclass(frozen=True, slots=True)
class MacrionTarget:
    """Macrion Jr membership logger destination for one guild."""

    guild_id: int
    log_channel_id: int | None = None


@dataclass(frozen=True, slots=True)
class PiProfile:
    """Pi Discord MCP bridge static profile defaults (never broadened by PAK guilds)."""

    owner_user_ids: frozenset[int] = frozenset({1230848174218940416})
    allowed_guild_ids: frozenset[int] = frozenset()
    allowed_channel_ids: frozenset[int] = frozenset()


@dataclass(frozen=True, slots=True)
class BotProfile:
    """Checked-in Discord snowflake & feature profile for production or Pi Test."""

    name: str
    pak_guilds: tuple[PakGuildProfile, ...] = ()
    pak_management_guild_id: int | None = None
    pak_clans: tuple[PakClanProfile, ...] = ()
    macrion_targets: tuple[MacrionTarget, ...] = ()
    pi: PiProfile = PiProfile()
    coc_key_name: str = pak_settings.DEFAULT_COC_KEY_NAME


# Production profile: checked-in production guild and log channel IDs.
PRODUCTION_PROFILE = BotProfile(
    name="production",
    pak_guilds=(
        PakGuildProfile(guild_id=1467409035824464038),
        PakGuildProfile(guild_id=873498658946027552),
        PakGuildProfile(guild_id=1575347712432279622),
    ),
    pak_management_guild_id=PRODUCTION_PAK_MANAGEMENT_GUILD_ID,
    pak_clans=PRODUCTION_PAK_CLANS,
    macrion_targets=(
        MacrionTarget(guild_id=1545719919642025984, log_channel_id=1572172971945238578),
        MacrionTarget(guild_id=1467409035824464038, log_channel_id=1578976060736016404),
    ),
    pi=PiProfile(
        owner_user_ids=frozenset({1230848174218940416}),
    ),
    coc_key_name=pak_settings.DEFAULT_COC_KEY_NAME,
)

# Pi Test profile: no real IDs checked into git; populated locally from gitignored `pi/local_profile.py`
# (or `pi/pak/local_settings.py` / `*_TEST_*` env). Never falls back to PRODUCTION_PROFILE.
TEST_PROFILE = BotProfile(
    name="test",
    pak_guilds=(),
    pak_management_guild_id=None,
    pak_clans=(),
    macrion_targets=(),
    pi=PiProfile(
        owner_user_ids=frozenset({1230848174218940416}),
    ),
    coc_key_name=pak_settings.DEFAULT_COC_KEY_NAME,
)


def _parse_int(raw: str | None, name: str) -> int | None:
    text = (raw or "").strip()
    if not text:
        return None
    if not text.isdigit() or int(text) <= 0:
        raise RuntimeError(f"{name} must be a positive integer.")
    return int(text)


def _load_local_test_profile() -> tuple[
    tuple[PakGuildProfile, ...],
    int | None,
    tuple[PakClanProfile, ...],
    tuple[MacrionTarget, ...],
]:
    """Load gitignored `pi/local_profile.py` only in non-Render local test mode."""
    if os.getenv("RENDER", "").strip().lower() == "true":
        return (), None, (), ()
    try:
        from pi import local_profile  # type: ignore[import-not-found]
    except ImportError:
        return (), None, (), ()
    pak_g = tuple(getattr(local_profile, "PAK_TEST_GUILDS", ()) or ())
    pak_mgmt = getattr(local_profile, "PAK_TEST_MANAGEMENT_GUILD_ID", None)
    if pak_mgmt is not None and (not isinstance(pak_mgmt, int) or pak_mgmt <= 0):
        pak_mgmt = None
    pak_c = tuple(getattr(local_profile, "PAK_TEST_CLANS", ()) or ())
    mac_t = tuple(getattr(local_profile, "MACRION_TEST_TARGETS", ()) or ())
    return pak_g, pak_mgmt, pak_c, mac_t


def get_profile(*, test_mode: bool) -> BotProfile:
    if not test_mode:
        return PRODUCTION_PROFILE
    loaded = _load_local_test_profile()
    if len(loaded) == 2:
        local_pak, local_mac = loaded  # type: ignore[misc]
        local_mgmt = None
        local_clans: tuple[PakClanProfile, ...] = ()
    else:
        local_pak, local_mgmt, local_clans, local_mac = loaded
    return BotProfile(
        name=TEST_PROFILE.name,
        pak_guilds=local_pak or TEST_PROFILE.pak_guilds,
        pak_management_guild_id=local_mgmt,
        pak_clans=local_clans or TEST_PROFILE.pak_clans,
        macrion_targets=local_mac or TEST_PROFILE.macrion_targets,
        pi=TEST_PROFILE.pi,
        coc_key_name=TEST_PROFILE.coc_key_name,
    )


def resolve_pak_guilds(
    profile: BotProfile,
    env: Mapping[str, str],
    *,
    test_mode: bool,
) -> tuple[PakGuildProfile, ...]:
    """Resolve configured PAK guilds from code profile, with local overrides or transitional env fallback."""
    if test_mode:
        explicit_test_gid = _parse_int(env.get("PAK_TEST_GUILD_ID"), "PAK_TEST_GUILD_ID")
        local_gid = (
            pak_settings.DISCORD_GUILD_ID
            if getattr(pak_settings, "_LOCAL_OVERRIDES_ACTIVE", False)
            and isinstance(pak_settings.DISCORD_GUILD_ID, int)
            and pak_settings.DISCORD_GUILD_ID > 0
            else None
        )
        override_gid = explicit_test_gid or local_gid
        if override_gid is not None:
            existing = {g.guild_id: g for g in profile.pak_guilds}
            if override_gid in existing:
                base = existing[override_gid]
                return (
                    PakGuildProfile(
                        guild_id=override_gid,
                        clan_tag=base.clan_tag,
                        clan_name=base.clan_name,
                        roster_watch_interval_seconds=pak_settings.ROSTER_WATCH_INTERVAL_SECONDS,
                    ),
                )
            return (
                PakGuildProfile(
                    guild_id=override_gid,
                    roster_watch_interval_seconds=pak_settings.ROSTER_WATCH_INTERVAL_SECONDS,
                ),
            )
        return profile.pak_guilds

    if profile.pak_guilds:
        return profile.pak_guilds

    # Transitional fallback only when PRODUCTION_PROFILE.pak_guilds is empty.
    for key in ("PAK_GUILD_ID", "PAK_DISCORD_GUILD_ID"):
        gid = _parse_int(env.get(key), key)
        if gid is not None:
            return (PakGuildProfile(guild_id=gid),)
    return ()


def resolve_pak_management_guild_id(
    profile: BotProfile,
    env: Mapping[str, str],
    *,
    pak_guilds: tuple[PakGuildProfile, ...],
    test_mode: bool,
) -> int | None:
    """Resolve the authoritative PAK management guild ID without production fallback in test mode."""
    if test_mode:
        explicit = _parse_int(env.get("PAK_TEST_MANAGEMENT_GUILD_ID"), "PAK_TEST_MANAGEMENT_GUILD_ID")
        if explicit is not None:
            return explicit
        if profile.pak_management_guild_id is not None:
            return profile.pak_management_guild_id
        return pak_guilds[0].guild_id if pak_guilds else None

    if profile.pak_management_guild_id is not None:
        return profile.pak_management_guild_id
    return pak_guilds[0].guild_id if pak_guilds else None


def resolve_pak_clans(
    profile: BotProfile,
    *,
    test_mode: bool,
) -> tuple[PakClanProfile, ...]:
    """Resolve managed PAK clans; test mode never falls back to production Discord category IDs."""
    if profile.pak_clans:
        return profile.pak_clans
    if test_mode:
        return DEFAULT_TEST_PAK_CLANS
    return PRODUCTION_PAK_CLANS


def resolve_macrion_targets(
    profile: BotProfile,
    env: Mapping[str, str],
    *,
    test_mode: bool,
) -> tuple[MacrionTarget, ...]:
    """Resolve Macrion Jr targets; never redirect a channel ID to a different guild."""
    if test_mode:
        test_gid = _parse_int(env.get("MACRION_TEST_GUILD_ID"), "MACRION_TEST_GUILD_ID")
        test_cid = _parse_int(env.get("MACRION_TEST_LOG_CHANNEL_ID"), "MACRION_TEST_LOG_CHANNEL_ID")
        if test_gid is not None and test_cid is not None:
            return (MacrionTarget(guild_id=test_gid, log_channel_id=test_cid),)
        return profile.macrion_targets

    env_gid = _parse_int(env.get("MACRION_DISCORD_GUILD_ID"), "MACRION_DISCORD_GUILD_ID") or _parse_int(
        env.get("DISCORD_GUILD_ID"), "DISCORD_GUILD_ID"
    )
    env_cid = _parse_int(env.get("MACRION_DISCORD_LOG_CHANNEL_ID"), "MACRION_DISCORD_LOG_CHANNEL_ID") or _parse_int(
        env.get("DISCORD_LOG_CHANNEL_ID"), "DISCORD_LOG_CHANNEL_ID"
    )

    if not profile.macrion_targets:
        if env_gid is not None and env_cid is not None:
            return (MacrionTarget(guild_id=env_gid, log_channel_id=env_cid),)
        return ()

    resolved: list[MacrionTarget] = []
    for target in profile.macrion_targets:
        if target.log_channel_id is not None:
            resolved.append(target)
        elif env_gid == target.guild_id and env_cid is not None:
            resolved.append(MacrionTarget(guild_id=target.guild_id, log_channel_id=env_cid))
        else:
            resolved.append(target)
    return tuple(resolved)
