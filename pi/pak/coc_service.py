from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import coc

from . import settings
from .config import AppConfig
from .fwastats import normalize_tag


class CocConfigurationError(RuntimeError):
    """Raised when official Clash of Clans API credentials are not configured."""


class CocFetchError(RuntimeError):
    """Raised when fetching live clan membership from the official CoC API fails or is invalid."""


class CocPrivateWarLogError(CocFetchError):
    """Raised when a clan's war log is set to private on the official CoC API."""


@dataclass(frozen=True, slots=True)
class LiveClanMember:
    """Live clan member from Supercell's official Clash of Clans API."""

    tag: str
    name: str
    town_hall: int | None = None
    role: str | None = None


@dataclass(frozen=True, slots=True)
class LiveClanSnapshot:
    """Live clan metadata and member list from the official Clash of Clans API."""

    clan_tag: str
    clan_name: str
    members: tuple[LiveClanMember, ...]


@dataclass(frozen=True, slots=True)
class LivePlayerInfo:
    """Resolved player identity from Supercell's official Clash of Clans API."""

    tag: str
    name: str


@dataclass(frozen=True, slots=True)
class LiveWarAttack:
    """Single attack performed in a standard Clash of Clans war."""

    order: int | None
    defender_tag: str | None
    stars: int
    destruction_percentage: float
    duration_seconds: int | None = None


@dataclass(frozen=True, slots=True)
class LiveWarMember:
    """Single war participant summary from the official CoC API."""

    tag: str
    name: str
    town_hall: int | None
    map_position: int | None
    attacks: tuple[LiveWarAttack, ...]
    defense_count: int = 0
    best_opponent_stars: int | None = None
    best_opponent_destruction: float | None = None


@dataclass(frozen=True, slots=True)
class LiveWarClan:
    """One side (home clan or opponent) in a standard Clash of Clans war."""

    tag: str
    name: str
    level: int | None
    stars: int
    destruction_percentage: float
    attacks_used: int
    total_attacks: int
    max_stars: int
    members: tuple[LiveWarMember, ...] = ()


@dataclass(frozen=True, slots=True)
class LiveCurrentWar:
    """Standard (non-CWL) current war snapshot from the official CoC API."""

    clan_tag: str
    state: str
    status: str | None
    team_size: int | None
    attacks_per_member: int | None
    preparation_start_time: str | None
    start_time: str | None
    end_time: str | None
    clan: LiveWarClan | None
    opponent: LiveWarClan | None


def _timestamp_iso_utc(raw: Any) -> str | None:
    if raw is None:
        return None
    dt = getattr(raw, "time", raw)
    if not isinstance(dt, datetime):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _enum_or_str(raw: Any) -> str:
    if raw is None:
        return ""
    value = getattr(raw, "value", raw)
    return str(value).strip()


def _serialize_war_clan(raw_clan: Any, *, fallback_tag: str, team_size: int, attacks_per_member: int) -> LiveWarClan:
    raw_tag = str(getattr(raw_clan, "tag", "") or "").strip()
    tag = normalize_tag(raw_tag) if raw_tag else fallback_tag
    name = str(getattr(raw_clan, "name", "") or tag).strip() or tag
    level_raw = getattr(raw_clan, "level", None)
    level = int(level_raw) if isinstance(level_raw, int) and not isinstance(level_raw, bool) else None
    stars_raw = getattr(raw_clan, "stars", None)
    stars = int(stars_raw) if isinstance(stars_raw, int) and not isinstance(stars_raw, bool) else 0
    dest_raw = getattr(raw_clan, "destruction", None)
    destruction = round(float(dest_raw), 2) if isinstance(dest_raw, (int, float)) and not isinstance(dest_raw, bool) else 0.0
    used_raw = getattr(raw_clan, "attacks_used", None)
    attacks_used = int(used_raw) if isinstance(used_raw, int) and not isinstance(used_raw, bool) else 0
    total_raw = getattr(raw_clan, "total_attacks", None)
    total_attacks = (
        int(total_raw)
        if isinstance(total_raw, int) and not isinstance(total_raw, bool)
        else team_size * attacks_per_member
    )
    max_stars_raw = getattr(raw_clan, "max_stars", None)
    max_stars = (
        int(max_stars_raw)
        if isinstance(max_stars_raw, int) and not isinstance(max_stars_raw, bool)
        else team_size * 3
    )

    members: list[LiveWarMember] = []
    for raw_member in getattr(raw_clan, "members", None) or ():
        m_tag_raw = str(getattr(raw_member, "tag", "") or "").strip()
        if not m_tag_raw:
            continue
        m_tag = normalize_tag(m_tag_raw)
        m_name = str(getattr(raw_member, "name", "") or "Unknown").strip() or "Unknown"
        m_th = getattr(raw_member, "town_hall", None)
        m_pos = getattr(raw_member, "map_position", None)
        def_count = getattr(raw_member, "defense_count", None)

        attacks: list[LiveWarAttack] = []
        for raw_atk in getattr(raw_member, "attacks", None) or ():
            atk_order = getattr(raw_atk, "order", None)
            def_tag_raw = str(getattr(raw_atk, "defender_tag", "") or "").strip()
            atk_stars = getattr(raw_atk, "stars", 0)
            atk_dest = getattr(raw_atk, "destruction", 0.0)
            atk_dur = getattr(raw_atk, "duration", None)
            attacks.append(
                LiveWarAttack(
                    order=int(atk_order) if isinstance(atk_order, int) and not isinstance(atk_order, bool) else None,
                    defender_tag=normalize_tag(def_tag_raw) if def_tag_raw else None,
                    stars=int(atk_stars) if isinstance(atk_stars, int) and not isinstance(atk_stars, bool) else 0,
                    destruction_percentage=(
                        round(float(atk_dest), 2)
                        if isinstance(atk_dest, (int, float)) and not isinstance(atk_dest, bool)
                        else 0.0
                    ),
                    duration_seconds=int(atk_dur) if isinstance(atk_dur, int) and not isinstance(atk_dur, bool) else None,
                )
            )
        attacks.sort(key=lambda a: (a.order is None, a.order or 0))

        best_def = getattr(raw_member, "best_opponent_attack", None)
        best_stars_raw = getattr(best_def, "stars", None) if best_def is not None else None
        best_dest_raw = getattr(best_def, "destruction", None) if best_def is not None else None

        members.append(
            LiveWarMember(
                tag=m_tag,
                name=m_name,
                town_hall=int(m_th) if isinstance(m_th, int) and not isinstance(m_th, bool) else None,
                map_position=int(m_pos) if isinstance(m_pos, int) and not isinstance(m_pos, bool) else None,
                attacks=tuple(attacks),
                defense_count=int(def_count) if isinstance(def_count, int) and not isinstance(def_count, bool) else 0,
                best_opponent_stars=(
                    int(best_stars_raw)
                    if isinstance(best_stars_raw, int) and not isinstance(best_stars_raw, bool)
                    else None
                ),
                best_opponent_destruction=(
                    round(float(best_dest_raw), 2)
                    if isinstance(best_dest_raw, (int, float)) and not isinstance(best_dest_raw, bool)
                    else None
                ),
            )
        )
    members.sort(key=lambda m: (m.map_position is None, m.map_position or 0, m.tag))

    return LiveWarClan(
        tag=tag,
        name=name,
        level=level,
        stars=stars,
        destruction_percentage=destruction,
        attacks_used=attacks_used,
        total_attacks=total_attacks,
        max_stars=max_stars,
        members=tuple(members),
    )


@dataclass(slots=True)
class CocService:
    """Manages Supercell official Clash of Clans API authentication and live clan lookups."""

    config: AppConfig
    _client: coc.Client | None = None
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    @property
    def configured(self) -> bool:
        return bool((self.config.coc_email and self.config.coc_password) or self.config.coc_tokens)

    @property
    def auth_mode(self) -> str:
        if self.config.coc_email and self.config.coc_password:
            return "email/password"
        if self.config.coc_tokens:
            return "manual tokens"
        return "unset"

    async def get_client(self) -> coc.Client:
        if self._client is not None:
            return self._client

        async with self._lock:
            if self._client is not None:
                return self._client

            if not self.configured:
                raise CocConfigurationError(
                    "Clash of Clans API is not configured. Set COC_EMAIL + COC_PASSWORD or COC_TOKENS."
                )

            if (
                settings._LOCAL_OVERRIDES_ACTIVE
                and self.config.coc_email
                and self.config.coc_password
                and not self.config.coc_tokens
                and self.config.coc_key_names == settings.DEFAULT_COC_KEY_NAME
            ):
                raise CocConfigurationError(
                    "Local testing with COC_EMAIL + COC_PASSWORD requires a distinct "
                    "COC_KEY_NAME in bot/local_settings.py so Render's production key is not replaced."
                )

            client = coc.Client(
                key_count=self.config.coc_key_count,
                key_names=self.config.coc_key_names,
                throttle_limit=self.config.coc_throttle_limit,
            )

            try:
                if self.config.coc_email and self.config.coc_password:
                    await client.login(self.config.coc_email, self.config.coc_password)
                else:
                    await client.login_with_tokens(*self.config.coc_tokens)
            except Exception:
                await client.close()
                raise

            self._client = client
            return client

    async def fetch_clan_snapshot(self, clan_tag: str) -> LiveClanSnapshot:
        """Fetch live clan membership from the official CoC API, rejecting invalid/empty payloads."""
        normalized_clan = normalize_tag(clan_tag)
        client = await self.get_client()
        try:
            clan: Any = await client.get_clan(normalized_clan)
        except coc.NotFound as exc:
            raise CocFetchError(f"Clan {normalized_clan} was not found on the official CoC API.") from exc
        except coc.ClashOfClansException as exc:
            raise CocFetchError(f"CoC API error for {normalized_clan}: {exc}") from exc
        except Exception as exc:
            raise CocFetchError(f"Failed to fetch {normalized_clan} from CoC API: {exc}") from exc

        if clan is None:
            raise CocFetchError(f"CoC API returned an empty clan response for {normalized_clan}.")

        raw_members = list(getattr(clan, "members", None) or ())
        reported_count = getattr(clan, "member_count", None)
        if not raw_members:
            if reported_count in (None, 0):
                raise CocFetchError(
                    f"CoC API returned 0 members for {normalized_clan}; ignoring to protect baseline."
                )
            raise CocFetchError(
                f"CoC API returned no member objects despite member_count={reported_count} for {normalized_clan}."
            )

        members: list[LiveClanMember] = []
        seen_tags: set[str] = set()
        for member in raw_members:
            raw_tag = str(getattr(member, "tag", "") or "").strip()
            if not raw_tag:
                continue
            tag = normalize_tag(raw_tag)
            if tag in seen_tags:
                continue
            seen_tags.add(tag)

            name = str(getattr(member, "name", "") or "Unknown").strip()
            th = getattr(member, "town_hall", None)
            role_obj = getattr(member, "role", None)
            role = str(getattr(role_obj, "in_game_name", None) or role_obj or "").strip() or None
            members.append(
                LiveClanMember(
                    tag=tag,
                    name=name,
                    town_hall=int(th) if isinstance(th, int) else None,
                    role=role,
                )
            )

        if not members:
            raise CocFetchError(f"CoC API returned no valid member tags for {normalized_clan}.")

        clan_name = str(getattr(clan, "name", "") or normalized_clan).strip()
        resp_tag = normalize_tag(str(getattr(clan, "tag", "") or normalized_clan))
        return LiveClanSnapshot(
            clan_tag=resp_tag,
            clan_name=clan_name,
            members=tuple(members),
        )

    async def fetch_player(self, player_tag: str) -> LivePlayerInfo:
        """Verify and resolve a player's tag and name via the official CoC API."""
        normalized_tag = normalize_tag(player_tag)
        client = await self.get_client()
        try:
            player: Any = await client.get_player(normalized_tag)
        except coc.NotFound as exc:
            raise CocFetchError(f"Player {normalized_tag} was not found on the official CoC API.") from exc
        except coc.ClashOfClansException as exc:
            raise CocFetchError(f"CoC API error for player {normalized_tag}: {exc}") from exc
        except Exception as exc:
            raise CocFetchError(f"Failed to fetch player {normalized_tag} from CoC API: {exc}") from exc

        if player is None:
            raise CocFetchError(f"CoC API returned an empty response for player {normalized_tag}.")

        resolved_tag = normalize_tag(str(getattr(player, "tag", "") or normalized_tag))
        resolved_name = str(getattr(player, "name", "") or "Unknown").strip() or "Unknown"
        return LivePlayerInfo(tag=resolved_tag, name=resolved_name)

    async def fetch_current_war(self, clan_tag: str) -> LiveCurrentWar:
        """Fetch standard (non-CWL) current war status for a clan from the official CoC API."""
        normalized_clan = normalize_tag(clan_tag)
        client = await self.get_client()
        try:
            war: Any = await client.get_clan_war(normalized_clan)
        except coc.PrivateWarLog as exc:
            raise CocPrivateWarLogError(
                f"Clan {normalized_clan} has a private war log on the official CoC API."
            ) from exc
        except coc.NotFound as exc:
            raise CocFetchError(f"Clan {normalized_clan} was not found on the official CoC API.") from exc
        except coc.ClashOfClansException as exc:
            raise CocFetchError(f"CoC API error for current war of {normalized_clan}: {exc}") from exc
        except Exception as exc:
            raise CocFetchError(f"Failed to fetch current war for {normalized_clan} from CoC API: {exc}") from exc

        if war is None:
            raise CocFetchError(f"CoC API returned an empty current war response for {normalized_clan}.")

        state = _enum_or_str(getattr(war, "state", None)) or "unknown"
        if state == "notInWar":
            return LiveCurrentWar(
                clan_tag=normalized_clan,
                state=state,
                status=None,
                team_size=None,
                attacks_per_member=None,
                preparation_start_time=None,
                start_time=None,
                end_time=None,
                clan=None,
                opponent=None,
            )

        team_size_raw = getattr(war, "team_size", None)
        team_size = int(team_size_raw) if isinstance(team_size_raw, int) and not isinstance(team_size_raw, bool) else 0
        apm_raw = getattr(war, "attacks_per_member", None)
        attacks_per_member = (
            int(apm_raw) if isinstance(apm_raw, int) and not isinstance(apm_raw, bool) else 2
        )
        raw_status = str(getattr(war, "status", "") or "").strip()
        raw_clan = getattr(war, "clan", None)
        raw_opponent = getattr(war, "opponent", None)

        clan = (
            _serialize_war_clan(
                raw_clan,
                fallback_tag=normalized_clan,
                team_size=team_size,
                attacks_per_member=attacks_per_member,
            )
            if raw_clan is not None
            else None
        )
        opponent = (
            _serialize_war_clan(
                raw_opponent,
                fallback_tag="",
                team_size=team_size,
                attacks_per_member=attacks_per_member,
            )
            if raw_opponent is not None
            else None
        )
        return LiveCurrentWar(
            clan_tag=clan.tag if clan is not None and clan.tag else normalized_clan,
            state=state,
            status=raw_status or None,
            team_size=team_size or None,
            attacks_per_member=attacks_per_member or None,
            preparation_start_time=_timestamp_iso_utc(getattr(war, "preparation_start_time", None)),
            start_time=_timestamp_iso_utc(getattr(war, "start_time", None)),
            end_time=_timestamp_iso_utc(getattr(war, "end_time", None)),
            clan=clan,
            opponent=opponent,
        )

    async def close(self) -> None:
        if self._client is None:
            return
        await self._client.close()
        self._client = None
