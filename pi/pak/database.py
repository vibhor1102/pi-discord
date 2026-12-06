from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
import logging
from pathlib import Path

import asyncpg

from .coc_service import LiveClanMember
from .fwastats import normalize_tag

LOGGER = logging.getLogger(__name__)
MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
MIGRATION_PATH = MIGRATIONS_DIR / "001_roster_watcher.sql"


@dataclass(frozen=True, slots=True)
class RosterWatcherConfig:
    guild_id: int
    clan_tag: str | None
    clan_name: str | None
    alert_channel_id: int | None
    enabled: bool
    seeded_at: datetime | None
    last_polled_at: datetime | None
    updated_by: int | None = None
    setup_completed: bool = False

    @property
    def is_configured(self) -> bool:
        return bool(self.clan_tag and self.alert_channel_id)

    @property
    def is_active(self) -> bool:
        return self.enabled and self.is_configured


@dataclass(frozen=True, slots=True)
class WatchedMember:
    player_tag: str
    player_name: str
    town_hall: int | None = None
    role: str | None = None
    last_seen_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class AllowlistEntry:
    player_tag: str
    player_name: str | None = None
    added_by: int | None = None
    added_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class MigrationConflict:
    clan_tag: str
    guild_ids: tuple[int, ...]
    tables: tuple[str, ...]
    reason: str


@dataclass(frozen=True, slots=True)
class MigrationReport:
    migrated_clans: tuple[str, ...] = ()
    already_authoritative: tuple[str, ...] = ()
    conflicts: tuple[MigrationConflict, ...] = ()

    @property
    def has_conflicts(self) -> bool:
        return bool(self.conflicts)


class Database:
    """PostgreSQL connection pool and roster-watcher persistence."""

    def __init__(self, dsn: str | None) -> None:
        self._dsn = dsn
        self._pool: asyncpg.Pool | None = None

    @property
    def connected(self) -> bool:
        return self._pool is not None

    async def connect(self) -> None:
        if not self._dsn:
            LOGGER.info("DATABASE_URL not set; running without database.")
            return
        self._pool = await asyncpg.create_pool(self._dsn, min_size=0, max_size=3)
        await self.apply_migrations()
        LOGGER.info("Connected to PostgreSQL.")

    async def apply_migrations(self) -> None:
        if self._pool is None:
            return
        migration_files = sorted(MIGRATIONS_DIR.glob("*.sql"))
        async with self._pool.acquire() as conn:
            for path in migration_files:
                await conn.execute(path.read_text(encoding="utf-8"))

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def get_watcher_config(
        self,
        guild_id: int,
        clan_tag: str | None = None,
    ) -> RosterWatcherConfig | None:
        if self._pool is None:
            return None
        async with self._pool.acquire() as conn:
            if clan_tag is not None:
                norm_clan = normalize_tag(clan_tag)
                row = await conn.fetchrow(
                    """
                    SELECT guild_id, clan_tag, clan_name, alert_channel_id, enabled,
                           setup_completed, seeded_at, last_polled_at, updated_by
                    FROM roster_watcher_config
                    WHERE guild_id = $1 AND clan_tag = $2
                    """,
                    guild_id,
                    norm_clan,
                )
            else:
                row = await conn.fetchrow(
                    """
                    SELECT guild_id, clan_tag, clan_name, alert_channel_id, enabled,
                           setup_completed, seeded_at, last_polled_at, updated_by
                    FROM roster_watcher_config
                    WHERE guild_id = $1
                    ORDER BY updated_at DESC, clan_tag ASC
                    LIMIT 1
                    """,
                    guild_id,
                )
        if row is None:
            return None
        return _row_to_config(row)

    async def list_watcher_configs(self, guild_id: int | None = None) -> list[RosterWatcherConfig]:
        if self._pool is None:
            return []
        async with self._pool.acquire() as conn:
            if guild_id is None:
                rows = await conn.fetch(
                    """
                    SELECT guild_id, clan_tag, clan_name, alert_channel_id, enabled,
                           setup_completed, seeded_at, last_polled_at, updated_by
                    FROM roster_watcher_config
                    ORDER BY guild_id, clan_tag
                    """
                )
            else:
                rows = await conn.fetch(
                    """
                    SELECT guild_id, clan_tag, clan_name, alert_channel_id, enabled,
                           setup_completed, seeded_at, last_polled_at, updated_by
                    FROM roster_watcher_config
                    WHERE guild_id = $1
                    ORDER BY clan_tag
                    """,
                    guild_id,
                )
        return [_row_to_config(row) for row in rows]

    async def list_enabled_configs(self) -> list[RosterWatcherConfig]:
        if self._pool is None:
            return []
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT guild_id, clan_tag, clan_name, alert_channel_id, enabled,
                       setup_completed, seeded_at, last_polled_at, updated_by
                FROM roster_watcher_config
                WHERE enabled = TRUE
                  AND clan_tag IS NOT NULL
                  AND alert_channel_id IS NOT NULL
                ORDER BY guild_id, clan_tag
                """
            )
        return [_row_to_config(row) for row in rows]

    async def upsert_watcher_config(
        self,
        guild_id: int,
        *,
        clan_tag: str | None = None,
        clan_name: str | None = None,
        alert_channel_id: int | None = None,
        enabled: bool | None = None,
        setup_completed: bool | None = None,
        updated_by: int | None = None,
    ) -> RosterWatcherConfig:
        if self._pool is None:
            raise RuntimeError("Database is not connected.")

        norm_tag_arg = normalize_tag(clan_tag) if clan_tag else None
        existing = await self.get_watcher_config(guild_id, norm_tag_arg)
        norm_tag = norm_tag_arg or (existing.clan_tag if existing else None)
        if not norm_tag:
            raise ValueError("clan_tag is required when creating a watcher config.")

        final_name = clan_name if clan_name is not None else (existing.clan_name if existing else None)
        final_channel = (
            alert_channel_id
            if alert_channel_id is not None
            else (existing.alert_channel_id if existing else None)
        )
        final_enabled = enabled if enabled is not None else (existing.enabled if existing else False)
        final_completed = (
            setup_completed
            if setup_completed is not None
            else (existing.setup_completed if existing else False)
        )
        if not norm_tag or not final_channel:
            final_enabled = False

        clan_changed = existing is not None and existing.clan_tag != norm_tag
        seeded_at = None if clan_changed else (existing.seeded_at if existing else None)
        if clan_changed and setup_completed is None:
            final_completed = False

        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO roster_watcher_config (
                    guild_id, clan_tag, clan_name, alert_channel_id, enabled,
                    setup_completed, seeded_at, updated_by, updated_at
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, NOW())
                ON CONFLICT (guild_id, clan_tag) DO UPDATE SET
                    clan_name = EXCLUDED.clan_name,
                    alert_channel_id = EXCLUDED.alert_channel_id,
                    enabled = EXCLUDED.enabled,
                    setup_completed = EXCLUDED.setup_completed,
                    seeded_at = EXCLUDED.seeded_at,
                    updated_by = EXCLUDED.updated_by,
                    updated_at = NOW()
                RETURNING guild_id, clan_tag, clan_name, alert_channel_id, enabled,
                          setup_completed, seeded_at, last_polled_at, updated_by
                """,
                guild_id,
                norm_tag,
                final_name,
                final_channel,
                final_enabled,
                final_completed,
                seeded_at,
                updated_by,
            )
        assert row is not None
        return _row_to_config(row)

    async def migrate_legacy_roster_data(
        self,
        management_guild_id: int,
        managed_clan_tags: Sequence[str] = (),
    ) -> MigrationReport:
        """Idempotently move unambiguous legacy guild-scoped clan data to management_guild_id.

        If competing data exists across multiple guilds for the same clan_tag, report the
        conflict and leave all rows for that clan_tag untouched (never union or discard).
        """
        if self._pool is None:
            return MigrationReport()

        discovered_tags: set[str] = {normalize_tag(t) for t in managed_clan_tags if t.strip()}
        async with self._pool.acquire() as conn:
            for table in (
                "roster_watcher_config",
                "roster_watcher_members",
                "roster_watcher_allowlist",
            ):
                rows = await conn.fetch(
                    f"SELECT DISTINCT clan_tag FROM {table} WHERE clan_tag IS NOT NULL AND btrim(clan_tag) <> ''"
                )
                for row in rows:
                    discovered_tags.add(normalize_tag(row["clan_tag"]))

            migrated: list[str] = []
            already_ok: list[str] = []
            conflicts: list[MigrationConflict] = []

            for clan_tag in sorted(discovered_tags):
                guild_ids: set[int] = set()
                tables_present: list[str] = []
                for table in (
                    "roster_watcher_config",
                    "roster_watcher_members",
                    "roster_watcher_allowlist",
                ):
                    g_rows = await conn.fetch(
                        f"SELECT DISTINCT guild_id FROM {table} WHERE clan_tag = $1",
                        clan_tag,
                    )
                    if g_rows:
                        tables_present.append(table)
                        guild_ids.update(int(r["guild_id"]) for r in g_rows)

                if not guild_ids:
                    continue
                if guild_ids == {management_guild_id}:
                    already_ok.append(clan_tag)
                    continue
                if len(guild_ids) > 1:
                    conflict = MigrationConflict(
                        clan_tag=clan_tag,
                        guild_ids=tuple(sorted(guild_ids)),
                        tables=tuple(tables_present),
                        reason=(
                            f"Competing data for {clan_tag} across guilds "
                            f"{sorted(guild_ids)} in {tables_present}; left untouched."
                        ),
                    )
                    conflicts.append(conflict)
                    LOGGER.error("Roster migration conflict: %s", conflict.reason)
                    continue

                legacy_guild_id = next(iter(guild_ids))
                async with conn.transaction():
                    await conn.execute(
                        "UPDATE roster_watcher_config SET guild_id = $1 WHERE guild_id = $2 AND clan_tag = $3",
                        management_guild_id,
                        legacy_guild_id,
                        clan_tag,
                    )
                    await conn.execute(
                        "UPDATE roster_watcher_members SET guild_id = $1 WHERE guild_id = $2 AND clan_tag = $3",
                        management_guild_id,
                        legacy_guild_id,
                        clan_tag,
                    )
                    await conn.execute(
                        "UPDATE roster_watcher_allowlist SET guild_id = $1 WHERE guild_id = $2 AND clan_tag = $3",
                        management_guild_id,
                        legacy_guild_id,
                        clan_tag,
                    )
                migrated.append(clan_tag)
                LOGGER.info(
                    "Migrated legacy roster data for clan %s from guild %s to authoritative guild %s.",
                    clan_tag,
                    legacy_guild_id,
                    management_guild_id,
                )

        return MigrationReport(
            migrated_clans=tuple(migrated),
            already_authoritative=tuple(already_ok),
            conflicts=tuple(conflicts),
        )

    async def get_clan_roster(self, guild_id: int, clan_tag: str) -> list[WatchedMember]:
        if self._pool is None:
            return []
        norm_clan = normalize_tag(clan_tag)
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT player_tag, player_name, town_hall, role, last_seen_at
                FROM roster_watcher_members
                WHERE guild_id = $1 AND clan_tag = $2
                ORDER BY town_hall DESC NULLS LAST, player_name ASC
                """,
                guild_id,
                norm_clan,
            )
        return [
            WatchedMember(
                player_tag=row["player_tag"],
                player_name=row["player_name"],
                town_hall=row["town_hall"],
                role=row["role"],
                last_seen_at=row["last_seen_at"],
            )
            for row in rows
        ]

    async def save_clan_roster_snapshot(
        self,
        guild_id: int,
        clan_tag: str,
        clan_name: str,
        members: tuple[LiveClanMember, ...] | list[LiveClanMember],
    ) -> None:
        if self._pool is None:
            raise RuntimeError("Database is not connected.")
        norm_clan = normalize_tag(clan_tag)
        tags = [normalize_tag(m.tag) for m in members]
        rows = [
            (guild_id, norm_clan, normalize_tag(m.tag), m.name, m.town_hall, m.role)
            for m in members
        ]
        name_updates = [(guild_id, norm_clan, normalize_tag(m.tag), m.name) for m in members]

        async with self._pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    """
                    DELETE FROM roster_watcher_members
                    WHERE guild_id = $1 AND clan_tag = $2
                      AND NOT (player_tag = ANY($3::text[]))
                    """,
                    guild_id,
                    norm_clan,
                    tags,
                )
                await conn.executemany(
                    """
                    INSERT INTO roster_watcher_members (
                        guild_id, clan_tag, player_tag, player_name, town_hall, role, last_seen_at
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, NOW())
                    ON CONFLICT (guild_id, clan_tag, player_tag) DO UPDATE SET
                        player_name = EXCLUDED.player_name,
                        town_hall = EXCLUDED.town_hall,
                        role = EXCLUDED.role,
                        last_seen_at = NOW()
                    """,
                    rows,
                )
                await conn.executemany(
                    """
                    UPDATE roster_watcher_allowlist
                    SET player_name = $4
                    WHERE guild_id = $1 AND clan_tag = $2 AND player_tag = $3
                      AND (player_name IS DISTINCT FROM $4)
                    """,
                    name_updates,
                )
                await conn.execute(
                    """
                    UPDATE roster_watcher_config
                    SET clan_name = $2,
                        seeded_at = COALESCE(seeded_at, NOW()),
                        last_polled_at = NOW(),
                        updated_at = NOW()
                    WHERE guild_id = $1 AND clan_tag = $3
                    """,
                    guild_id,
                    clan_name,
                    norm_clan,
                )

    async def get_allowlist(self, guild_id: int, clan_tag: str) -> list[AllowlistEntry]:
        if self._pool is None:
            return []
        norm_clan = normalize_tag(clan_tag)
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT player_tag, player_name, added_by, added_at
                FROM roster_watcher_allowlist
                WHERE guild_id = $1 AND clan_tag = $2
                ORDER BY COALESCE(player_name, player_tag) ASC, player_tag ASC
                """,
                guild_id,
                norm_clan,
            )
        return [
            AllowlistEntry(
                player_tag=row["player_tag"],
                player_name=row["player_name"],
                added_by=row["added_by"],
                added_at=row["added_at"],
            )
            for row in rows
        ]

    async def add_allowlist_entries(
        self,
        guild_id: int,
        clan_tag: str,
        entries: list[tuple[str, str | None]],
        *,
        added_by: int | None = None,
    ) -> tuple[int, int]:
        """Add or update allowlist entries; returns (newly_added_count, updated_or_existing_count)."""
        if self._pool is None:
            raise RuntimeError("Database is not connected.")
        if not entries:
            return 0, 0
        norm_clan = normalize_tag(clan_tag)
        deduped: dict[str, str | None] = {}
        for raw_tag, name in entries:
            tag = normalize_tag(raw_tag)
            deduped[tag] = name.strip() if name else deduped.get(tag)

        existing = {e.player_tag for e in await self.get_allowlist(guild_id, norm_clan)}
        added_count = sum(1 for tag in deduped if tag not in existing)
        existing_count = len(deduped) - added_count

        rows = [(guild_id, norm_clan, tag, name, added_by) for tag, name in deduped.items()]
        async with self._pool.acquire() as conn:
            await conn.executemany(
                """
                INSERT INTO roster_watcher_allowlist (
                    guild_id, clan_tag, player_tag, player_name, added_by, added_at
                )
                VALUES ($1, $2, $3, $4, $5, NOW())
                ON CONFLICT (guild_id, clan_tag, player_tag) DO UPDATE SET
                    player_name = COALESCE(EXCLUDED.player_name, roster_watcher_allowlist.player_name)
                """,
                rows,
            )
        return added_count, existing_count

    async def add_allowlist_player(
        self,
        guild_id: int,
        clan_tag: str,
        player_tag: str,
        player_name: str | None,
        *,
        added_by: int | None = None,
    ) -> bool:
        """Atomically insert one allowlist player. Returns True if newly added, False if already present."""
        if self._pool is None:
            raise RuntimeError("Database is not connected.")
        norm_clan = normalize_tag(clan_tag)
        norm_tag = normalize_tag(player_tag)
        clean_name = player_name.strip() if player_name else None
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO roster_watcher_allowlist (
                    guild_id, clan_tag, player_tag, player_name, added_by, added_at
                )
                VALUES ($1, $2, $3, $4, $5, NOW())
                ON CONFLICT (guild_id, clan_tag, player_tag) DO NOTHING
                RETURNING player_tag
                """,
                guild_id,
                norm_clan,
                norm_tag,
                clean_name,
                added_by,
            )
            if row is None and clean_name:
                await conn.execute(
                    """
                    UPDATE roster_watcher_allowlist
                    SET player_name = $4
                    WHERE guild_id = $1 AND clan_tag = $2 AND player_tag = $3
                      AND player_name IS NULL
                    """,
                    guild_id,
                    norm_clan,
                    norm_tag,
                    clean_name,
                )
        return row is not None

    async def remove_allowlist_player(
        self,
        guild_id: int,
        clan_tag: str,
        player_tag: str,
    ) -> bool:
        """Atomically remove one allowlist player. Returns True if removed, False if absent."""
        if self._pool is None:
            raise RuntimeError("Database is not connected.")
        norm_clan = normalize_tag(clan_tag)
        norm_tag = normalize_tag(player_tag)
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                DELETE FROM roster_watcher_allowlist
                WHERE guild_id = $1 AND clan_tag = $2 AND player_tag = $3
                RETURNING player_tag
                """,
                guild_id,
                norm_clan,
                norm_tag,
            )
        return row is not None

    async def remove_allowlist_tags(
        self,
        guild_id: int,
        clan_tag: str,
        tags: list[str],
    ) -> int:
        if self._pool is None or not tags:
            return 0
        norm_clan = normalize_tag(clan_tag)
        norm_tags = [normalize_tag(tag) for tag in tags]
        async with self._pool.acquire() as conn:
            status = await conn.execute(
                """
                DELETE FROM roster_watcher_allowlist
                WHERE guild_id = $1 AND clan_tag = $2
                  AND player_tag = ANY($3::text[])
                """,
                guild_id,
                norm_clan,
                norm_tags,
            )
        try:
            return int(status.split()[-1])
        except (ValueError, IndexError):
            return 0

    async def get_away_allowlisted_members(
        self,
        guild_id: int,
        clan_tag: str,
    ) -> list[AllowlistEntry]:
        if self._pool is None:
            return []
        norm_clan = normalize_tag(clan_tag)
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT a.player_tag, a.player_name, a.added_by, a.added_at
                FROM roster_watcher_allowlist a
                WHERE a.guild_id = $1
                  AND a.clan_tag = $2
                  AND NOT EXISTS (
                      SELECT 1
                      FROM roster_watcher_members m
                      WHERE m.guild_id = a.guild_id
                        AND m.clan_tag = a.clan_tag
                        AND m.player_tag = a.player_tag
                  )
                ORDER BY COALESCE(a.player_name, a.player_tag) ASC, a.player_tag ASC
                """,
                guild_id,
                norm_clan,
            )
        return [
            AllowlistEntry(
                player_tag=row["player_tag"],
                player_name=row["player_name"],
                added_by=row["added_by"],
                added_at=row["added_at"],
            )
            for row in rows
        ]


def _row_to_config(row: asyncpg.Record) -> RosterWatcherConfig:
    return RosterWatcherConfig(
        guild_id=row["guild_id"],
        clan_tag=row["clan_tag"],
        clan_name=row["clan_name"],
        alert_channel_id=row["alert_channel_id"],
        enabled=bool(row["enabled"]),
        seeded_at=row["seeded_at"],
        last_polled_at=row["last_polled_at"],
        updated_by=row["updated_by"],
        setup_completed=bool(row["setup_completed"]),
    )
