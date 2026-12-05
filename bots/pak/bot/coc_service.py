from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import coc

from . import settings
from .config import AppConfig
from .fwastats import normalize_tag


class CocConfigurationError(RuntimeError):
    """Raised when official Clash of Clans API credentials are not configured."""


class CocFetchError(RuntimeError):
    """Raised when fetching live clan membership from the official CoC API fails or is invalid."""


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

    async def close(self) -> None:
        if self._client is None:
            return
        await self._client.close()
        self._client = None
