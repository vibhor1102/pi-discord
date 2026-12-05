from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Protocol


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def canonical_json(data: dict[str, Any]) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def compute_subscription_id(
    principal: str,
    callback_url: str,
    event_name: str,
    arguments: dict[str, Any],
) -> str:
    material = canonical_json(
        {
            "principal": principal,
            "callback_url": callback_url,
            "event_name": event_name,
            "arguments": arguments,
        }
    )
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]
    return f"sub_{digest}"


@dataclass(slots=True)
class SubscriptionRecord:
    id: str
    principal: str
    event_name: str
    arguments: dict[str, Any]
    arguments_json: str
    callback_url: str
    signing_secret: str
    previous_secret: str | None = None
    previous_secret_expires_at: datetime | None = None
    expires_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class MuteRule:
    """Self-service timed mute rule (persistence seam for future commands/UI)."""

    scope_key: str
    user_id: str
    muted_until: datetime
    guild_id: str | None = None
    channel_id: str | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class RateLimitRule:
    """Per-sender rate limit configuration (persistence seam)."""

    scope_key: str
    max_events: int
    window_seconds: int


class BridgeStore(Protocol):
    async def connect(self) -> None: ...
    async def close(self) -> None: ...
    async def upsert_subscription(self, record: SubscriptionRecord) -> SubscriptionRecord: ...
    async def get_subscription(self, sub_id: str) -> SubscriptionRecord | None: ...
    async def delete_subscription(
        self,
        principal: str,
        event_name: str,
        arguments_json: str,
        callback_url: str,
    ) -> bool: ...
    async def list_active_subscriptions(
        self,
        event_name: str,
        *,
        now: datetime | None = None,
    ) -> list[SubscriptionRecord]: ...
    async def is_callback_verified(
        self,
        principal: str,
        callback_url: str,
        *,
        now: datetime | None = None,
    ) -> bool: ...
    async def mark_callback_verified(
        self,
        principal: str,
        callback_url: str,
        verified_until: datetime,
    ) -> None: ...
    async def set_mute_rule(self, rule: MuteRule) -> None: ...
    async def clear_mute_rule(self, scope_key: str) -> bool: ...
    async def is_muted(
        self,
        user_id: str,
        *,
        guild_id: str | None = None,
        channel_id: str | None = None,
        now: datetime | None = None,
    ) -> bool: ...
    async def set_rate_limit_rule(self, rule: RateLimitRule) -> None: ...
    async def check_and_record_rate_limit(
        self,
        scope_key: str,
        *,
        now: datetime | None = None,
    ) -> bool: ...


def _dt_to_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _iso_to_dt(raw: str | None) -> datetime | None:
    if raw is None:
        return None
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class SqliteBridgeStore:
    """Local SQLite store for subscriptions, verification cache, mutes, and rate-limit rules.

    Never stores Discord message text.
    """

    def __init__(self, path: Path | str) -> None:
        self._path = str(path)
        self._conn: sqlite3.Connection | None = None
        self._rate_windows: dict[str, deque[float]] = {}

    async def connect(self) -> None:
        if self._path != ":memory:":
            Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS pi_bridge_subscriptions (
                id TEXT PRIMARY KEY,
                principal TEXT NOT NULL,
                event_name TEXT NOT NULL,
                arguments_json TEXT NOT NULL,
                callback_url TEXT NOT NULL,
                signing_secret TEXT NOT NULL,
                previous_secret TEXT,
                previous_secret_expires_at TEXT,
                expires_at TEXT,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_pi_bridge_sub_event
                ON pi_bridge_subscriptions (event_name);

            CREATE TABLE IF NOT EXISTS pi_bridge_verification_cache (
                principal TEXT NOT NULL,
                callback_url TEXT NOT NULL,
                verified_until TEXT NOT NULL,
                PRIMARY KEY (principal, callback_url)
            );

            CREATE TABLE IF NOT EXISTS pi_bridge_mute_rules (
                scope_key TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                guild_id TEXT,
                channel_id TEXT,
                muted_until TEXT NOT NULL,
                reason TEXT
            );

            CREATE TABLE IF NOT EXISTS pi_bridge_rate_limit_rules (
                scope_key TEXT PRIMARY KEY,
                max_events INTEGER NOT NULL,
                window_seconds INTEGER NOT NULL
            );
            """
        )
        self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("SqliteBridgeStore is not connected.")
        return self._conn

    @staticmethod
    def _row_to_subscription(row: sqlite3.Row) -> SubscriptionRecord:
        return SubscriptionRecord(
            id=row["id"],
            principal=row["principal"],
            event_name=row["event_name"],
            arguments=json.loads(row["arguments_json"]),
            arguments_json=row["arguments_json"],
            callback_url=row["callback_url"],
            signing_secret=row["signing_secret"],
            previous_secret=row["previous_secret"],
            previous_secret_expires_at=_iso_to_dt(row["previous_secret_expires_at"]),
            expires_at=_iso_to_dt(row["expires_at"]),
        )

    async def upsert_subscription(self, record: SubscriptionRecord) -> SubscriptionRecord:
        conn = self._require_conn()
        now_iso = _dt_to_iso(utc_now())
        conn.execute(
            """
            INSERT INTO pi_bridge_subscriptions (
                id, principal, event_name, arguments_json, callback_url,
                signing_secret, previous_secret, previous_secret_expires_at,
                expires_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                signing_secret = excluded.signing_secret,
                previous_secret = excluded.previous_secret,
                previous_secret_expires_at = excluded.previous_secret_expires_at,
                expires_at = excluded.expires_at,
                updated_at = excluded.updated_at
            """,
            (
                record.id,
                record.principal,
                record.event_name,
                record.arguments_json,
                record.callback_url,
                record.signing_secret,
                record.previous_secret,
                _dt_to_iso(record.previous_secret_expires_at),
                _dt_to_iso(record.expires_at),
                now_iso,
            ),
        )
        conn.commit()
        return record

    async def get_subscription(self, sub_id: str) -> SubscriptionRecord | None:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT * FROM pi_bridge_subscriptions WHERE id = ?",
            (sub_id,),
        ).fetchone()
        return self._row_to_subscription(row) if row is not None else None

    async def delete_subscription(
        self,
        principal: str,
        event_name: str,
        arguments_json: str,
        callback_url: str,
    ) -> bool:
        conn = self._require_conn()
        cur = conn.execute(
            """
            DELETE FROM pi_bridge_subscriptions
            WHERE principal = ? AND event_name = ? AND arguments_json = ? AND callback_url = ?
            """,
            (principal, event_name, arguments_json, callback_url),
        )
        conn.commit()
        return cur.rowcount > 0

    async def list_active_subscriptions(
        self,
        event_name: str,
        *,
        now: datetime | None = None,
    ) -> list[SubscriptionRecord]:
        conn = self._require_conn()
        current = now or utc_now()
        rows = conn.execute(
            "SELECT * FROM pi_bridge_subscriptions WHERE event_name = ?",
            (event_name,),
        ).fetchall()
        active: list[SubscriptionRecord] = []
        for row in rows:
            rec = self._row_to_subscription(row)
            if rec.expires_at is None or rec.expires_at > current:
                active.append(rec)
        return active

    async def is_callback_verified(
        self,
        principal: str,
        callback_url: str,
        *,
        now: datetime | None = None,
    ) -> bool:
        conn = self._require_conn()
        current = now or utc_now()
        row = conn.execute(
            """
            SELECT verified_until FROM pi_bridge_verification_cache
            WHERE principal = ? AND callback_url = ?
            """,
            (principal, callback_url),
        ).fetchone()
        if row is None:
            return False
        verified_until = _iso_to_dt(row["verified_until"])
        return verified_until is not None and verified_until > current

    async def mark_callback_verified(
        self,
        principal: str,
        callback_url: str,
        verified_until: datetime,
    ) -> None:
        conn = self._require_conn()
        conn.execute(
            """
            INSERT INTO pi_bridge_verification_cache (principal, callback_url, verified_until)
            VALUES (?, ?, ?)
            ON CONFLICT(principal, callback_url) DO UPDATE SET
                verified_until = excluded.verified_until
            """,
            (principal, callback_url, _dt_to_iso(verified_until)),
        )
        conn.commit()

    async def set_mute_rule(self, rule: MuteRule) -> None:
        conn = self._require_conn()
        conn.execute(
            """
            INSERT INTO pi_bridge_mute_rules (
                scope_key, user_id, guild_id, channel_id, muted_until, reason
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(scope_key) DO UPDATE SET
                muted_until = excluded.muted_until,
                reason = excluded.reason
            """,
            (
                rule.scope_key,
                rule.user_id,
                rule.guild_id,
                rule.channel_id,
                _dt_to_iso(rule.muted_until),
                rule.reason,
            ),
        )
        conn.commit()

    async def clear_mute_rule(self, scope_key: str) -> bool:
        conn = self._require_conn()
        cur = conn.execute("DELETE FROM pi_bridge_mute_rules WHERE scope_key = ?", (scope_key,))
        conn.commit()
        return cur.rowcount > 0

    async def is_muted(
        self,
        user_id: str,
        *,
        guild_id: str | None = None,
        channel_id: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        conn = self._require_conn()
        current = now or utc_now()
        rows = conn.execute(
            "SELECT guild_id, channel_id, muted_until FROM pi_bridge_mute_rules WHERE user_id = ?",
            (user_id,),
        ).fetchall()
        for row in rows:
            muted_until = _iso_to_dt(row["muted_until"])
            if muted_until is None or muted_until <= current:
                continue
            row_guild = row["guild_id"]
            row_channel = row["channel_id"]
            if row_guild is not None and row_guild != guild_id:
                continue
            if row_channel is not None and row_channel != channel_id:
                continue
            return True
        return False

    async def set_rate_limit_rule(self, rule: RateLimitRule) -> None:
        conn = self._require_conn()
        conn.execute(
            """
            INSERT INTO pi_bridge_rate_limit_rules (scope_key, max_events, window_seconds)
            VALUES (?, ?, ?)
            ON CONFLICT(scope_key) DO UPDATE SET
                max_events = excluded.max_events,
                window_seconds = excluded.window_seconds
            """,
            (rule.scope_key, rule.max_events, rule.window_seconds),
        )
        conn.commit()

    async def check_and_record_rate_limit(
        self,
        scope_key: str,
        *,
        now: datetime | None = None,
    ) -> bool:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT max_events, window_seconds FROM pi_bridge_rate_limit_rules WHERE scope_key = ?",
            (scope_key,),
        ).fetchone()
        if row is None:
            return True
        max_events = int(row["max_events"])
        window_seconds = int(row["window_seconds"])
        if max_events <= 0 or window_seconds <= 0:
            return False
        ts = (now or utc_now()).timestamp()
        window = self._rate_windows.setdefault(scope_key, deque())
        cutoff = ts - window_seconds
        while window and window[0] <= cutoff:
            window.popleft()
        if len(window) >= max_events:
            return False
        window.append(ts)
        return True


class PostgresBridgeStore:
    """Explicit PostgreSQL store for production across redeploys (uses PI_DATABASE_URL only)."""

    def __init__(self, database_url: str) -> None:
        self._database_url = database_url
        self._pool: Any = None
        self._rate_windows: dict[str, deque[float]] = {}

    async def connect(self) -> None:
        import asyncpg  # lazy import so offline SQLite mode works without asyncpg

        self._pool = await asyncpg.create_pool(self._database_url, min_size=1, max_size=5)
        migration_path = Path(__file__).resolve().parent / "migrations" / "001_pi_bridge.sql"
        sql = migration_path.read_text(encoding="utf-8")
        async with self._pool.acquire() as conn:
            await conn.execute(sql)

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    def _require_pool(self) -> Any:
        if self._pool is None:
            raise RuntimeError("PostgresBridgeStore is not connected.")
        return self._pool

    @staticmethod
    def _row_to_subscription(row: Any) -> SubscriptionRecord:
        return SubscriptionRecord(
            id=row["id"],
            principal=row["principal"],
            event_name=row["event_name"],
            arguments=json.loads(row["arguments_json"]),
            arguments_json=row["arguments_json"],
            callback_url=row["callback_url"],
            signing_secret=row["signing_secret"],
            previous_secret=row["previous_secret"],
            previous_secret_expires_at=row["previous_secret_expires_at"],
            expires_at=row["expires_at"],
        )

    async def upsert_subscription(self, record: SubscriptionRecord) -> SubscriptionRecord:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO pi_bridge_subscriptions (
                    id, principal, event_name, arguments_json, callback_url,
                    signing_secret, previous_secret, previous_secret_expires_at,
                    expires_at, updated_at
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, NOW())
                ON CONFLICT(id) DO UPDATE SET
                    signing_secret = EXCLUDED.signing_secret,
                    previous_secret = EXCLUDED.previous_secret,
                    previous_secret_expires_at = EXCLUDED.previous_secret_expires_at,
                    expires_at = EXCLUDED.expires_at,
                    updated_at = NOW()
                """,
                record.id,
                record.principal,
                record.event_name,
                record.arguments_json,
                record.callback_url,
                record.signing_secret,
                record.previous_secret,
                record.previous_secret_expires_at,
                record.expires_at,
            )
        return record

    async def get_subscription(self, sub_id: str) -> SubscriptionRecord | None:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM pi_bridge_subscriptions WHERE id = $1", sub_id)
        return self._row_to_subscription(row) if row is not None else None

    async def delete_subscription(
        self,
        principal: str,
        event_name: str,
        arguments_json: str,
        callback_url: str,
    ) -> bool:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            status = await conn.execute(
                """
                DELETE FROM pi_bridge_subscriptions
                WHERE principal = $1 AND event_name = $2 AND arguments_json = $3 AND callback_url = $4
                """,
                principal,
                event_name,
                arguments_json,
                callback_url,
            )
        return status != "DELETE 0"

    async def list_active_subscriptions(
        self,
        event_name: str,
        *,
        now: datetime | None = None,
    ) -> list[SubscriptionRecord]:
        pool = self._require_pool()
        current = now or utc_now()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT * FROM pi_bridge_subscriptions
                WHERE event_name = $1 AND (expires_at IS NULL OR expires_at > $2)
                """,
                event_name,
                current,
            )
        return [self._row_to_subscription(row) for row in rows]

    async def is_callback_verified(
        self,
        principal: str,
        callback_url: str,
        *,
        now: datetime | None = None,
    ) -> bool:
        pool = self._require_pool()
        current = now or utc_now()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT verified_until FROM pi_bridge_verification_cache
                WHERE principal = $1 AND callback_url = $2
                """,
                principal,
                callback_url,
            )
        return row is not None and row["verified_until"] > current

    async def mark_callback_verified(
        self,
        principal: str,
        callback_url: str,
        verified_until: datetime,
    ) -> None:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO pi_bridge_verification_cache (principal, callback_url, verified_until)
                VALUES ($1, $2, $3)
                ON CONFLICT(principal, callback_url) DO UPDATE SET
                    verified_until = EXCLUDED.verified_until
                """,
                principal,
                callback_url,
                verified_until,
            )

    async def set_mute_rule(self, rule: MuteRule) -> None:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO pi_bridge_mute_rules (
                    scope_key, user_id, guild_id, channel_id, muted_until, reason
                ) VALUES ($1, $2, $3, $4, $5, $6)
                ON CONFLICT(scope_key) DO UPDATE SET
                    muted_until = EXCLUDED.muted_until,
                    reason = EXCLUDED.reason
                """,
                rule.scope_key,
                rule.user_id,
                rule.guild_id,
                rule.channel_id,
                rule.muted_until,
                rule.reason,
            )

    async def clear_mute_rule(self, scope_key: str) -> bool:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            status = await conn.execute("DELETE FROM pi_bridge_mute_rules WHERE scope_key = $1", scope_key)
        return status != "DELETE 0"

    async def is_muted(
        self,
        user_id: str,
        *,
        guild_id: str | None = None,
        channel_id: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        pool = self._require_pool()
        current = now or utc_now()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT guild_id, channel_id FROM pi_bridge_mute_rules
                WHERE user_id = $1 AND muted_until > $2
                """,
                user_id,
                current,
            )
        for row in rows:
            if row["guild_id"] is not None and row["guild_id"] != guild_id:
                continue
            if row["channel_id"] is not None and row["channel_id"] != channel_id:
                continue
            return True
        return False

    async def set_rate_limit_rule(self, rule: RateLimitRule) -> None:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO pi_bridge_rate_limit_rules (scope_key, max_events, window_seconds)
                VALUES ($1, $2, $3)
                ON CONFLICT(scope_key) DO UPDATE SET
                    max_events = EXCLUDED.max_events,
                    window_seconds = EXCLUDED.window_seconds,
                    updated_at = NOW()
                """,
                rule.scope_key,
                rule.max_events,
                rule.window_seconds,
            )

    async def check_and_record_rate_limit(
        self,
        scope_key: str,
        *,
        now: datetime | None = None,
    ) -> bool:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT max_events, window_seconds FROM pi_bridge_rate_limit_rules WHERE scope_key = $1",
                scope_key,
            )
        if row is None:
            return True
        max_events = int(row["max_events"])
        window_seconds = int(row["window_seconds"])
        if max_events <= 0 or window_seconds <= 0:
            return False
        ts = (now or utc_now()).timestamp()
        window = self._rate_windows.setdefault(scope_key, deque())
        cutoff = ts - window_seconds
        while window and window[0] <= cutoff:
            window.popleft()
        if len(window) >= max_events:
            return False
        window.append(ts)
        return True
