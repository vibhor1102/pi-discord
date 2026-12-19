from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import random
import secrets
from typing import TYPE_CHECKING, Any, Sequence

import asyncpg

if TYPE_CHECKING:
    from .database import Database

MAX_REQUIRED_ROLES = 3


@dataclass(frozen=True, slots=True)
class GiveawayRecord:
    """Persistent PAK giveaway row."""

    id: int
    guild_id: int
    channel_id: int
    message_id: int | None
    host_user_id: int
    donor_user_id: int | None
    required_role_id: int | None
    prize: str
    winner_count: int
    ends_at: datetime
    status: str
    closed_at: datetime | None
    announced: bool
    created_at: datetime
    required_role_ids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class GiveawayWinner:
    """Selected giveaway winner row."""

    id: int
    giveaway_id: int
    slot: int
    user_id: int
    is_active: bool
    replaced_by_user_id: int | None
    selected_at: datetime


@dataclass(frozen=True, slots=True)
class GiveawaySummary:
    """Lightweight summary for /giveaway redraw autocomplete."""

    id: int
    prize: str
    host_user_id: int
    active_winner_count: int
    closed_at: datetime | None


@dataclass(frozen=True, slots=True)
class JoinAttemptResult:
    """Outcome of a user's attempt to enter a giveaway."""

    outcome: str  # "joined" | "already_entered" | "ended" | "not_found"
    entry_count: int = 0


@dataclass(frozen=True, slots=True)
class LeaveAttemptResult:
    """Outcome of a user's attempt to leave a giveaway."""

    outcome: str  # "left" | "not_entered" | "ended" | "not_found"
    entry_count: int = 0


@dataclass(frozen=True, slots=True)
class DrawResult:
    """Result of closing and drawing a giveaway (or loading an unannounced draw)."""

    giveaway: GiveawayRecord
    active_winners: tuple[GiveawayWinner, ...]
    entrant_count: int


@dataclass(frozen=True, slots=True)
class RedrawResult:
    """Outcome of manually redrawing one active winner."""

    outcome: str  # "redrawn" | "not_found" | "not_drawn" | "winner_not_active" | "no_eligible_entrants"
    giveaway: GiveawayRecord | None = None
    replaced_user_id: int | None = None
    replacement_user_id: int | None = None
    active_winners: tuple[GiveawayWinner, ...] = ()
    entrant_count: int = 0


_GIVEAWAY_COLUMNS = """
    id, guild_id, channel_id, message_id, host_user_id, donor_user_id,
    required_role_id, required_role_ids, prize, winner_count, ends_at, status,
    closed_at, announced, created_at
"""


def normalize_required_role_ids(
    required_role_ids: Sequence[int] | None = None,
    *,
    required_role_id: int | None = None,
) -> tuple[int, ...]:
    """Deduplicate, preserve order, and enforce the maximum required-role limit."""
    deduped: list[int] = []
    seen: set[int] = set()
    sources: list[int] = []
    if required_role_ids:
        sources.extend(int(rid) for rid in required_role_ids if rid is not None)
    elif required_role_id is not None:
        sources.append(int(required_role_id))
    for rid in sources:
        if rid not in seen:
            seen.add(rid)
            deduped.append(rid)
    if len(deduped) > MAX_REQUIRED_ROLES:
        raise ValueError(f"At most {MAX_REQUIRED_ROLES} required roles are supported.")
    return tuple(deduped)


def _row_to_giveaway(row: asyncpg.Record) -> GiveawayRecord:
    raw_role_ids = row["required_role_ids"] if "required_role_ids" in row else None
    legacy_role_id = int(row["required_role_id"]) if row["required_role_id"] is not None else None
    role_ids = normalize_required_role_ids(
        list(raw_role_ids) if raw_role_ids else None,
        required_role_id=legacy_role_id,
    )
    return GiveawayRecord(
        id=int(row["id"]),
        guild_id=int(row["guild_id"]),
        channel_id=int(row["channel_id"]),
        message_id=int(row["message_id"]) if row["message_id"] is not None else None,
        host_user_id=int(row["host_user_id"]),
        donor_user_id=int(row["donor_user_id"]) if row["donor_user_id"] is not None else None,
        required_role_id=role_ids[0] if role_ids else None,
        required_role_ids=role_ids,
        prize=str(row["prize"]),
        winner_count=int(row["winner_count"]),
        ends_at=row["ends_at"],
        status=str(row["status"]),
        closed_at=row["closed_at"],
        announced=bool(row["announced"]),
        created_at=row["created_at"],
    )


def _row_to_winner(row: asyncpg.Record) -> GiveawayWinner:
    return GiveawayWinner(
        id=int(row["id"]),
        giveaway_id=int(row["giveaway_id"]),
        slot=int(row["slot"]),
        user_id=int(row["user_id"]),
        is_active=bool(row["is_active"]),
        replaced_by_user_id=(
            int(row["replaced_by_user_id"]) if row["replaced_by_user_id"] is not None else None
        ),
        selected_at=row["selected_at"],
    )


class GiveawayStore:
    """PostgreSQL persistence for PAK giveaways using Pi's shared asyncpg pool."""

    def __init__(self, db: "Database") -> None:
        self._db = db

    @property
    def connected(self) -> bool:
        return bool(self._db.connected and getattr(self._db, "_pool", None) is not None)

    def _require_pool(self) -> asyncpg.Pool:
        pool = getattr(self._db, "_pool", None)
        if pool is None:
            raise RuntimeError("Database is not connected.")
        return pool

    async def create_giveaway(
        self,
        *,
        guild_id: int,
        channel_id: int,
        host_user_id: int,
        prize: str,
        duration_seconds: float,
        winner_count: int = 1,
        donor_user_id: int | None = None,
        required_role_id: int | None = None,
        required_role_ids: Sequence[int] | None = None,
        ends_at: datetime | None = None,
    ) -> GiveawayRecord:
        role_ids = normalize_required_role_ids(
            required_role_ids,
            required_role_id=required_role_id,
        )
        primary_role_id = role_ids[0] if role_ids else None
        pool = self._require_pool()
        async with pool.acquire() as conn:
            if ends_at is not None:
                row = await conn.fetchrow(
                    f"""
                    INSERT INTO pak_giveaway.giveaways (
                        guild_id, channel_id, host_user_id, donor_user_id,
                        required_role_id, required_role_ids, prize, winner_count, ends_at
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                    RETURNING {_GIVEAWAY_COLUMNS}
                    """,
                    guild_id,
                    channel_id,
                    host_user_id,
                    donor_user_id,
                    primary_role_id,
                    list(role_ids),
                    prize,
                    winner_count,
                    ends_at,
                )
            else:
                row = await conn.fetchrow(
                    f"""
                    INSERT INTO pak_giveaway.giveaways (
                        guild_id, channel_id, host_user_id, donor_user_id,
                        required_role_id, required_role_ids, prize, winner_count, ends_at
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, NOW() + make_interval(secs => $9))
                    RETURNING {_GIVEAWAY_COLUMNS}
                    """,
                    guild_id,
                    channel_id,
                    host_user_id,
                    donor_user_id,
                    primary_role_id,
                    list(role_ids),
                    prize,
                    winner_count,
                    float(duration_seconds),
                )
        assert row is not None
        return _row_to_giveaway(row)

    async def set_giveaway_message_id(self, giveaway_id: int, message_id: int) -> None:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE pak_giveaway.giveaways SET message_id = $2 WHERE id = $1",
                giveaway_id,
                message_id,
            )

    async def delete_unposted_giveaway(self, giveaway_id: int) -> None:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM pak_giveaway.giveaways WHERE id = $1 AND message_id IS NULL",
                giveaway_id,
            )

    async def get_giveaway(
        self,
        giveaway_id: int,
        *,
        guild_id: int | None = None,
    ) -> GiveawayRecord | None:
        if not self.connected:
            return None
        pool = self._require_pool()
        async with pool.acquire() as conn:
            if guild_id is not None:
                row = await conn.fetchrow(
                    f"SELECT {_GIVEAWAY_COLUMNS} FROM pak_giveaway.giveaways WHERE id = $1 AND guild_id = $2",
                    giveaway_id,
                    guild_id,
                )
            else:
                row = await conn.fetchrow(
                    f"SELECT {_GIVEAWAY_COLUMNS} FROM pak_giveaway.giveaways WHERE id = $1",
                    giveaway_id,
                )
        return _row_to_giveaway(row) if row is not None else None

    async def get_giveaway_by_message(
        self,
        message_id: int,
        *,
        guild_id: int,
    ) -> GiveawayRecord | None:
        if not self.connected:
            return None
        pool = self._require_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"""
                SELECT {_GIVEAWAY_COLUMNS}
                FROM pak_giveaway.giveaways
                WHERE guild_id = $1 AND message_id = $2
                """,
                guild_id,
                message_id,
            )
        return _row_to_giveaway(row) if row is not None else None

    async def join_giveaway(
        self,
        giveaway_id: int,
        guild_id: int,
        user_id: int,
    ) -> JoinAttemptResult:
        """Atomically record one entry per user while enforcing active status and DB deadline."""
        pool = self._require_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                inserted = await conn.fetchrow(
                    """
                    INSERT INTO pak_giveaway.entries (giveaway_id, user_id)
                    SELECT g.id, $3
                    FROM pak_giveaway.giveaways g
                    WHERE g.id = $1
                      AND g.guild_id = $2
                      AND g.status = 'active'
                      AND g.ends_at > NOW()
                    ON CONFLICT (giveaway_id, user_id) DO NOTHING
                    RETURNING user_id
                    """,
                    giveaway_id,
                    guild_id,
                    user_id,
                )
                if inserted is not None:
                    count = await conn.fetchval(
                        "SELECT COUNT(*) FROM pak_giveaway.entries WHERE giveaway_id = $1",
                        giveaway_id,
                    )
                    return JoinAttemptResult(outcome="joined", entry_count=int(count or 0))

                meta = await conn.fetchrow(
                    """
                    SELECT status, (ends_at <= NOW()) AS expired
                    FROM pak_giveaway.giveaways
                    WHERE id = $1 AND guild_id = $2
                    """,
                    giveaway_id,
                    guild_id,
                )
                if meta is None:
                    return JoinAttemptResult(outcome="not_found")
                if meta["status"] != "active" or bool(meta["expired"]):
                    return JoinAttemptResult(outcome="ended")

                already = await conn.fetchval(
                    """
                    SELECT EXISTS(
                        SELECT 1 FROM pak_giveaway.entries WHERE giveaway_id = $1 AND user_id = $2
                    )
                    """,
                    giveaway_id,
                    user_id,
                )
                if already:
                    count = await conn.fetchval(
                        "SELECT COUNT(*) FROM pak_giveaway.entries WHERE giveaway_id = $1",
                        giveaway_id,
                    )
                    return JoinAttemptResult(outcome="already_entered", entry_count=int(count or 0))
                return JoinAttemptResult(outcome="ended")

    async def leave_giveaway(
        self,
        giveaway_id: int,
        guild_id: int,
        user_id: int,
    ) -> LeaveAttemptResult:
        """Atomically remove only the clicking user's entry while open and before DB cutoff."""
        pool = self._require_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                deleted = await conn.fetchrow(
                    """
                    DELETE FROM pak_giveaway.entries e
                    USING pak_giveaway.giveaways g
                    WHERE e.giveaway_id = g.id
                      AND g.id = $1
                      AND g.guild_id = $2
                      AND e.user_id = $3
                      AND g.status = 'active'
                      AND g.ends_at > NOW()
                    RETURNING e.user_id
                    """,
                    giveaway_id,
                    guild_id,
                    user_id,
                )
                if deleted is not None:
                    count = await conn.fetchval(
                        "SELECT COUNT(*) FROM pak_giveaway.entries WHERE giveaway_id = $1",
                        giveaway_id,
                    )
                    return LeaveAttemptResult(outcome="left", entry_count=int(count or 0))

                meta = await conn.fetchrow(
                    """
                    SELECT status, (ends_at <= NOW()) AS expired
                    FROM pak_giveaway.giveaways
                    WHERE id = $1 AND guild_id = $2
                    """,
                    giveaway_id,
                    guild_id,
                )
                if meta is None:
                    return LeaveAttemptResult(outcome="not_found")
                if meta["status"] != "active" or bool(meta["expired"]):
                    return LeaveAttemptResult(outcome="ended")
                return LeaveAttemptResult(outcome="not_entered")

    async def list_due_giveaways(self, *, guild_id: int | None = None) -> list[GiveawayRecord]:
        """Return active giveaways whose deadline has passed on the database clock."""
        if not self.connected:
            return []
        pool = self._require_pool()
        async with pool.acquire() as conn:
            if guild_id is not None:
                rows = await conn.fetch(
                    f"""
                    SELECT {_GIVEAWAY_COLUMNS}
                    FROM pak_giveaway.giveaways
                    WHERE guild_id = $1 AND status = 'active' AND ends_at <= NOW()
                    ORDER BY ends_at ASC, id ASC
                    """,
                    guild_id,
                )
            else:
                rows = await conn.fetch(
                    f"""
                    SELECT {_GIVEAWAY_COLUMNS}
                    FROM pak_giveaway.giveaways
                    WHERE status = 'active' AND ends_at <= NOW()
                    ORDER BY ends_at ASC, id ASC
                    """
                )
        return [_row_to_giveaway(r) for r in rows]

    async def list_unannounced_giveaways(self, *, guild_id: int | None = None) -> list[GiveawayRecord]:
        """Return already-drawn giveaways whose announcement was not yet recorded."""
        if not self.connected:
            return []
        pool = self._require_pool()
        async with pool.acquire() as conn:
            if guild_id is not None:
                rows = await conn.fetch(
                    f"""
                    SELECT {_GIVEAWAY_COLUMNS}
                    FROM pak_giveaway.giveaways
                    WHERE guild_id = $1 AND status = 'drawn' AND announced = FALSE
                    ORDER BY id ASC
                    """,
                    guild_id,
                )
            else:
                rows = await conn.fetch(
                    f"""
                    SELECT {_GIVEAWAY_COLUMNS}
                    FROM pak_giveaway.giveaways
                    WHERE status = 'drawn' AND announced = FALSE
                    ORDER BY id ASC
                    """
                )
        return [_row_to_giveaway(r) for r in rows]

    async def get_next_active_deadline(self, *, guild_id: int | None = None) -> tuple[datetime, float] | None:
        """Return (ends_at, seconds_until_due) for the earliest active giveaway, if any."""
        if not self.connected:
            return None
        pool = self._require_pool()
        async with pool.acquire() as conn:
            if guild_id is not None:
                row = await conn.fetchrow(
                    """
                    SELECT ends_at, EXTRACT(EPOCH FROM (ends_at - NOW())) AS seconds_left
                    FROM pak_giveaway.giveaways
                    WHERE guild_id = $1 AND status = 'active'
                    ORDER BY ends_at ASC, id ASC
                    LIMIT 1
                    """,
                    guild_id,
                )
            else:
                row = await conn.fetchrow(
                    """
                    SELECT ends_at, EXTRACT(EPOCH FROM (ends_at - NOW())) AS seconds_left
                    FROM pak_giveaway.giveaways
                    WHERE status = 'active'
                    ORDER BY ends_at ASC, id ASC
                    LIMIT 1
                    """
                )
        if row is None:
            return None
        return row["ends_at"], float(row["seconds_left"])

    async def close_and_draw_giveaway(
        self,
        giveaway_id: int,
        *,
        rng: random.Random | None = None,
    ) -> DrawResult | None:
        """Atomically close an overdue active giveaway and draw winners once."""
        pool = self._require_pool()
        chooser = rng or secrets.SystemRandom()
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    f"""
                    UPDATE pak_giveaway.giveaways
                    SET status = 'drawn',
                        closed_at = NOW()
                    WHERE id = $1
                      AND status = 'active'
                      AND ends_at <= NOW()
                    RETURNING {_GIVEAWAY_COLUMNS}
                    """,
                    giveaway_id,
                )
                if row is None:
                    return None
                giveaway = _row_to_giveaway(row)

                entry_rows = await conn.fetch(
                    """
                    SELECT user_id
                    FROM pak_giveaway.entries
                    WHERE giveaway_id = $1
                    ORDER BY entered_at ASC, user_id ASC
                    """,
                    giveaway_id,
                )
                entrant_ids = [int(r["user_id"]) for r in entry_rows]
                entrant_count = len(entrant_ids)
                pick_count = min(giveaway.winner_count, entrant_count)
                chosen_ids = chooser.sample(entrant_ids, pick_count) if pick_count > 0 else []

                winners: list[GiveawayWinner] = []
                for slot_idx, uid in enumerate(chosen_ids, start=1):
                    w_row = await conn.fetchrow(
                        """
                        INSERT INTO pak_giveaway.winners (giveaway_id, slot, user_id, is_active)
                        VALUES ($1, $2, $3, TRUE)
                        RETURNING id, giveaway_id, slot, user_id, is_active, replaced_by_user_id, selected_at
                        """,
                        giveaway_id,
                        slot_idx,
                        uid,
                    )
                    assert w_row is not None
                    winners.append(_row_to_winner(w_row))

        return DrawResult(
            giveaway=giveaway,
            active_winners=tuple(winners),
            entrant_count=entrant_count,
        )

    async def get_draw_result(
        self,
        giveaway_id: int,
        *,
        guild_id: int | None = None,
    ) -> DrawResult | None:
        """Fetch an existing giveaway's active winners and entrant count without modifying state."""
        if not self.connected:
            return None
        pool = self._require_pool()
        async with pool.acquire() as conn:
            if guild_id is not None:
                g_row = await conn.fetchrow(
                    f"SELECT {_GIVEAWAY_COLUMNS} FROM pak_giveaway.giveaways WHERE id = $1 AND guild_id = $2",
                    giveaway_id,
                    guild_id,
                )
            else:
                g_row = await conn.fetchrow(
                    f"SELECT {_GIVEAWAY_COLUMNS} FROM pak_giveaway.giveaways WHERE id = $1",
                    giveaway_id,
                )
            if g_row is None:
                return None
            w_rows = await conn.fetch(
                """
                SELECT id, giveaway_id, slot, user_id, is_active, replaced_by_user_id, selected_at
                FROM pak_giveaway.winners
                WHERE giveaway_id = $1 AND is_active = TRUE
                ORDER BY slot ASC
                """,
                giveaway_id,
            )
            count = await conn.fetchval(
                "SELECT COUNT(*) FROM pak_giveaway.entries WHERE giveaway_id = $1",
                giveaway_id,
            )
        return DrawResult(
            giveaway=_row_to_giveaway(g_row),
            active_winners=tuple(_row_to_winner(r) for r in w_rows),
            entrant_count=int(count or 0),
        )

    async def mark_giveaway_announced(self, giveaway_id: int) -> None:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE pak_giveaway.giveaways SET announced = TRUE WHERE id = $1",
                giveaway_id,
            )

    async def list_redrawable_giveaways(
        self,
        guild_id: int,
        *,
        host_user_id: int | None = None,
        limit: int = 25,
    ) -> list[GiveawaySummary]:
        """List recent drawn giveaways that have at least one active winner."""
        if not self.connected:
            return []
        pool = self._require_pool()
        async with pool.acquire() as conn:
            if host_user_id is not None:
                rows = await conn.fetch(
                    """
                    SELECT g.id, g.prize, g.host_user_id, g.closed_at,
                           COUNT(w.id) AS active_winner_count
                    FROM pak_giveaway.giveaways g
                    JOIN pak_giveaway.winners w
                      ON w.giveaway_id = g.id AND w.is_active = TRUE
                    WHERE g.guild_id = $1
                      AND g.status = 'drawn'
                      AND g.host_user_id = $2
                    GROUP BY g.id, g.prize, g.host_user_id, g.closed_at
                    ORDER BY g.id DESC
                    LIMIT $3
                    """,
                    guild_id,
                    host_user_id,
                    limit,
                )
            else:
                rows = await conn.fetch(
                    """
                    SELECT g.id, g.prize, g.host_user_id, g.closed_at,
                           COUNT(w.id) AS active_winner_count
                    FROM pak_giveaway.giveaways g
                    JOIN pak_giveaway.winners w
                      ON w.giveaway_id = g.id AND w.is_active = TRUE
                    WHERE g.guild_id = $1
                      AND g.status = 'drawn'
                    GROUP BY g.id, g.prize, g.host_user_id, g.closed_at
                    ORDER BY g.id DESC
                    LIMIT $2
                    """,
                    guild_id,
                    limit,
                )
        return [
            GiveawaySummary(
                id=int(r["id"]),
                prize=str(r["prize"]),
                host_user_id=int(r["host_user_id"]),
                active_winner_count=int(r["active_winner_count"]),
                closed_at=r["closed_at"],
            )
            for r in rows
        ]

    async def redraw_giveaway_winner(
        self,
        giveaway_id: int,
        *,
        guild_id: int,
        replaced_user_id: int,
        rng: random.Random | None = None,
    ) -> RedrawResult:
        """Replace one active winner with a random entrant not previously selected for this giveaway."""
        pool = self._require_pool()
        chooser = rng or secrets.SystemRandom()
        async with pool.acquire() as conn:
            async with conn.transaction():
                g_row = await conn.fetchrow(
                    f"""
                    SELECT {_GIVEAWAY_COLUMNS}
                    FROM pak_giveaway.giveaways
                    WHERE id = $1 AND guild_id = $2
                    FOR UPDATE
                    """,
                    giveaway_id,
                    guild_id,
                )
                if g_row is None:
                    return RedrawResult(outcome="not_found")
                giveaway = _row_to_giveaway(g_row)
                if giveaway.status != "drawn":
                    return RedrawResult(outcome="not_drawn", giveaway=giveaway)

                entrant_count = int(
                    await conn.fetchval(
                        "SELECT COUNT(*) FROM pak_giveaway.entries WHERE giveaway_id = $1",
                        giveaway_id,
                    )
                    or 0
                )

                target_row = await conn.fetchrow(
                    """
                    SELECT id, giveaway_id, slot, user_id, is_active, replaced_by_user_id, selected_at
                    FROM pak_giveaway.winners
                    WHERE giveaway_id = $1 AND user_id = $2 AND is_active = TRUE
                    FOR UPDATE
                    """,
                    giveaway_id,
                    replaced_user_id,
                )
                if target_row is None:
                    w_rows = await conn.fetch(
                        """
                        SELECT id, giveaway_id, slot, user_id, is_active, replaced_by_user_id, selected_at
                        FROM pak_giveaway.winners
                        WHERE giveaway_id = $1 AND is_active = TRUE
                        ORDER BY slot ASC
                        """,
                        giveaway_id,
                    )
                    return RedrawResult(
                        outcome="winner_not_active",
                        giveaway=giveaway,
                        active_winners=tuple(_row_to_winner(r) for r in w_rows),
                        entrant_count=entrant_count,
                    )

                eligible_rows = await conn.fetch(
                    """
                    SELECT e.user_id
                    FROM pak_giveaway.entries e
                    WHERE e.giveaway_id = $1
                      AND NOT EXISTS (
                          SELECT 1
                          FROM pak_giveaway.winners w
                          WHERE w.giveaway_id = e.giveaway_id
                            AND w.user_id = e.user_id
                      )
                    ORDER BY e.entered_at ASC, e.user_id ASC
                    """,
                    giveaway_id,
                )
                eligible_ids = [int(r["user_id"]) for r in eligible_rows]
                if not eligible_ids:
                    w_rows = await conn.fetch(
                        """
                        SELECT id, giveaway_id, slot, user_id, is_active, replaced_by_user_id, selected_at
                        FROM pak_giveaway.winners
                        WHERE giveaway_id = $1 AND is_active = TRUE
                        ORDER BY slot ASC
                        """,
                        giveaway_id,
                    )
                    return RedrawResult(
                        outcome="no_eligible_entrants",
                        giveaway=giveaway,
                        replaced_user_id=replaced_user_id,
                        active_winners=tuple(_row_to_winner(r) for r in w_rows),
                        entrant_count=entrant_count,
                    )

                replacement_uid = int(chooser.choice(eligible_ids))
                await conn.execute(
                    """
                    UPDATE pak_giveaway.winners
                    SET is_active = FALSE,
                        replaced_by_user_id = $2
                    WHERE id = $1 AND is_active = TRUE
                    """,
                    int(target_row["id"]),
                    replacement_uid,
                )
                await conn.execute(
                    """
                    INSERT INTO pak_giveaway.winners (giveaway_id, slot, user_id, is_active)
                    VALUES ($1, $2, $3, TRUE)
                    """,
                    giveaway_id,
                    int(target_row["slot"]),
                    replacement_uid,
                )

                updated_rows = await conn.fetch(
                    """
                    SELECT id, giveaway_id, slot, user_id, is_active, replaced_by_user_id, selected_at
                    FROM pak_giveaway.winners
                    WHERE giveaway_id = $1 AND is_active = TRUE
                    ORDER BY slot ASC
                    """,
                    giveaway_id,
                )

        return RedrawResult(
            outcome="redrawn",
            giveaway=giveaway,
            replaced_user_id=replaced_user_id,
            replacement_user_id=replacement_uid,
            active_winners=tuple(_row_to_winner(r) for r in updated_rows),
            entrant_count=entrant_count,
        )
