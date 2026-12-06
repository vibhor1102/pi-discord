from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import logging
from typing import Protocol

from .coc_service import CocConfigurationError, CocFetchError, LiveClanMember, LiveClanSnapshot
from .database import AllowlistEntry, RosterWatcherConfig, WatchedMember
from .fwastats import normalize_tag

LOGGER = logging.getLogger(__name__)


class RosterStore(Protocol):
    async def list_enabled_configs(self) -> list[RosterWatcherConfig]: ...
    async def get_clan_roster(self, guild_id: int, clan_tag: str) -> list[WatchedMember]: ...
    async def get_allowlist(self, guild_id: int, clan_tag: str) -> list[AllowlistEntry]: ...
    async def save_clan_roster_snapshot(
        self,
        guild_id: int,
        clan_tag: str,
        clan_name: str,
        members: tuple[LiveClanMember, ...] | list[LiveClanMember],
    ) -> None: ...


class SnapshotFetcher(Protocol):
    @property
    def configured(self) -> bool: ...
    async def fetch_clan_snapshot(self, clan_tag: str) -> LiveClanSnapshot: ...


@dataclass(frozen=True, slots=True)
class RosterDiff:
    """Difference between previous and current live CoC clan rosters."""

    joined_outsiders: tuple[LiveClanMember, ...]
    left_outsiders: tuple[WatchedMember, ...]
    joined_allowlisted: tuple[LiveClanMember, ...]
    left_allowlisted: tuple[WatchedMember, ...]

    @property
    def has_outsider_changes(self) -> bool:
        return bool(self.joined_outsiders or self.left_outsiders)


def compute_roster_diff(
    previous_members: list[WatchedMember],
    current_members: tuple[LiveClanMember, ...] | list[LiveClanMember],
    allowlisted_tags: set[str],
) -> RosterDiff:
    """Compute join/leave transitions split into outsiders (alert) vs allowlisted (silent)."""
    norm_allow = {normalize_tag(tag) for tag in allowlisted_tags if tag.strip()}
    prev_by_tag = {normalize_tag(m.player_tag): m for m in previous_members if m.player_tag.strip()}
    curr_by_tag = {normalize_tag(m.tag): m for m in current_members if m.tag.strip()}

    joined_outsiders: list[LiveClanMember] = []
    joined_allowlisted: list[LiveClanMember] = []
    for tag, member in curr_by_tag.items():
        if tag in prev_by_tag:
            continue
        if tag in norm_allow:
            joined_allowlisted.append(member)
        else:
            joined_outsiders.append(member)

    left_outsiders: list[WatchedMember] = []
    left_allowlisted: list[WatchedMember] = []
    for tag, member in prev_by_tag.items():
        if tag in curr_by_tag:
            continue
        if tag in norm_allow:
            left_allowlisted.append(member)
        else:
            left_outsiders.append(member)

    return RosterDiff(
        joined_outsiders=tuple(joined_outsiders),
        left_outsiders=tuple(left_outsiders),
        joined_allowlisted=tuple(joined_allowlisted),
        left_allowlisted=tuple(left_allowlisted),
    )


def format_roster_alert_lines(
    diff: RosterDiff,
    *,
    clan_name: str | None = None,
    clan_tag: str | None = None,
) -> str:
    """Format plain-text Discord alert lines for non-allowlisted joins and leaves."""
    lines: list[str] = []
    if clan_name and clan_tag:
        lines.append(f"**{clan_name}** (`{clan_tag}`)")
    elif clan_name:
        lines.append(f"**{clan_name}**")
    elif clan_tag:
        lines.append(f"`{clan_tag}`")

    for member in diff.joined_outsiders:
        name = member.name.strip() or "Unknown"
        lines.append(f"{name} ({member.tag}) joined the clan.")
    for member in diff.left_outsiders:
        name = member.player_name.strip() or "Unknown"
        lines.append(f"{name} ({member.player_tag}) left the clan.")
    return "\n".join(lines)


AlertSender = Callable[[int, str], Awaitable[None]]


class RosterWatcherService:
    """Polls official CoC clan membership and alerts on non-allowlisted joins/leaves."""

    def __init__(
        self,
        store: RosterStore,
        coc_service: SnapshotFetcher,
        send_alert: AlertSender,
        *,
        interval_seconds: int = 60,
    ) -> None:
        self.store = store
        self.coc_service = coc_service
        self.send_alert = send_alert
        self.interval_seconds = interval_seconds

    async def poll_guild_once(self, config: RosterWatcherConfig) -> str:
        """Poll one configured guild. Returns status: seeded, alerted, no_change, skipped, error."""
        if not config.is_active or not config.clan_tag or not config.alert_channel_id:
            return "skipped"
        if not self.coc_service.configured:
            return "skipped"

        try:
            snapshot = await self.coc_service.fetch_clan_snapshot(config.clan_tag)
        except (CocFetchError, CocConfigurationError) as exc:
            LOGGER.warning(
                "Roster poll failed for guild %s clan %s; preserving last snapshot: %s",
                config.guild_id,
                config.clan_tag,
                exc,
            )
            return "error"
        except Exception:
            LOGGER.exception(
                "Unexpected error polling guild %s clan %s; preserving last snapshot.",
                config.guild_id,
                config.clan_tag,
            )
            return "error"

        if config.seeded_at is None:
            await self.store.save_clan_roster_snapshot(
                config.guild_id,
                snapshot.clan_tag,
                snapshot.clan_name,
                snapshot.members,
            )
            LOGGER.info(
                "Silently seeded roster baseline for guild %s clan %s (%d members).",
                config.guild_id,
                snapshot.clan_tag,
                len(snapshot.members),
            )
            return "seeded"

        previous_members = await self.store.get_clan_roster(config.guild_id, snapshot.clan_tag)
        allowlist = await self.store.get_allowlist(config.guild_id, snapshot.clan_tag)
        allowlisted_tags = {entry.player_tag for entry in allowlist}

        diff = compute_roster_diff(previous_members, snapshot.members, allowlisted_tags)
        await self.store.save_clan_roster_snapshot(
            config.guild_id,
            snapshot.clan_tag,
            snapshot.clan_name,
            snapshot.members,
        )

        if not diff.has_outsider_changes:
            return "no_change"

        message = format_roster_alert_lines(
            diff,
            clan_name=snapshot.clan_name or config.clan_name,
            clan_tag=snapshot.clan_tag,
        )
        await self.send_alert(config.alert_channel_id, message)
        return "alerted"

    async def poll_all_enabled(self) -> None:
        if not self.coc_service.configured:
            return
        configs = await self.store.list_enabled_configs()
        for config in configs:
            await self.poll_guild_once(config)

    async def run_forever(self) -> None:
        LOGGER.info("Roster watcher loop started (interval=%ds).", self.interval_seconds)
        while True:
            try:
                await self.poll_all_enabled()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("Roster watcher cycle failed.")
            await asyncio.sleep(self.interval_seconds)
