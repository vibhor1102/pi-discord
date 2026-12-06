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


DEFAULT_SENDER_COOLDOWN_SECONDS = 30
DEFAULT_CHANNEL_MAX_PER_MINUTE = 6
MAX_SENDER_COOLDOWN_SECONDS = 3600
MAX_CHANNEL_MAX_PER_MINUTE = 60
VALID_RULE_MODES = frozenset({"allow", "mute"})
VALID_RULE_EVENT_TYPES = frozenset({"mention", "reply", "question", "*"})


def compute_rule_id(
    mode: str,
    channel_id: str | None,
    author_id: str | None,
    event_type: str,
) -> str:
    material = canonical_json(
        {
            "mode": mode,
            "channel_id": channel_id,
            "author_id": author_id,
            "event_type": event_type,
        }
    )
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]
    return f"rule_{digest}"


@dataclass(frozen=True, slots=True)
class InboundEventRule:
    """Scoped inbound event allow or mute override (never stores message text)."""

    rule_id: str
    mode: str
    channel_id: str | None
    author_id: str | None
    event_type: str
    expires_at: datetime | None = None
    reason: str | None = None
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class DebounceConfig:
    """Bounded sender cooldown + per-channel wake cap."""

    sender_cooldown_seconds: int = DEFAULT_SENDER_COOLDOWN_SECONDS
    channel_max_per_minute: int = DEFAULT_CHANNEL_MAX_PER_MINUTE


@dataclass(frozen=True, slots=True)
class OwnerDmState:
    """Verified incoming 1:1 owner DM metadata (never stores message text)."""

    user_id: str
    dm_channel_id: str
    last_message_id: str
    verified_at: datetime
    bot_user_id: str | None = None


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
    async def upsert_inbound_rule(self, rule: InboundEventRule) -> InboundEventRule: ...
    async def remove_inbound_rule(self, rule_id: str) -> bool: ...
    async def list_inbound_rules(
        self,
        *,
        now: datetime | None = None,
        include_expired: bool = False,
    ) -> list[InboundEventRule]: ...
    async def get_debounce_config(self) -> DebounceConfig: ...
    async def set_debounce_config(self, config: DebounceConfig) -> DebounceConfig: ...
    async def check_and_record_dispatch(
        self,
        author_id: str,
        channel_id: str,
        *,
        is_dm: bool,
        bypass_sender_cooldown: bool = False,
        now: datetime | None = None,
    ) -> tuple[bool, str | None]: ...
    async def record_verified_owner_dm(
        self,
        user_id: str,
        dm_channel_id: str,
        message_id: str,
        *,
        bot_user_id: str | None = None,
        now: datetime | None = None,
    ) -> None: ...
    async def get_verified_owner_dm(self, user_id: str) -> OwnerDmState | None: ...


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
        self._sender_last_wake: dict[str, float] = {}
        self._channel_wake_windows: dict[str, deque[float]] = {}
        self._rules_cache: list[InboundEventRule] | None = None
        self._debounce_cache: DebounceConfig | None = None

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

            CREATE TABLE IF NOT EXISTS pi_bridge_inbound_rules (
                rule_id TEXT PRIMARY KEY,
                mode TEXT NOT NULL,
                channel_id TEXT,
                author_id TEXT,
                event_type TEXT NOT NULL,
                expires_at TEXT,
                reason TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS pi_bridge_debounce_config (
                id TEXT PRIMARY KEY,
                sender_cooldown_seconds INTEGER NOT NULL,
                channel_max_per_minute INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS pi_bridge_owner_dm_state (
                user_id TEXT PRIMARY KEY,
                dm_channel_id TEXT NOT NULL,
                last_message_id TEXT NOT NULL,
                verified_at TEXT NOT NULL,
                bot_user_id TEXT
            );
            """
        )
        self._conn.commit()
        cols = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(pi_bridge_owner_dm_state)").fetchall()
        }
        if "bot_user_id" not in cols:
            self._conn.execute("ALTER TABLE pi_bridge_owner_dm_state ADD COLUMN bot_user_id TEXT")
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

    @staticmethod
    def _row_to_inbound_rule(row: Any) -> InboundEventRule:
        return InboundEventRule(
            rule_id=row["rule_id"],
            mode=row["mode"],
            channel_id=row["channel_id"],
            author_id=row["author_id"],
            event_type=row["event_type"],
            expires_at=row["expires_at"],
            reason=row["reason"],
            created_at=row["created_at"],
        )

    async def upsert_inbound_rule(self, rule: InboundEventRule) -> InboundEventRule:
        pool = self._require_pool()
        created = rule.created_at or utc_now()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO pi_bridge.pi_bridge_inbound_rules (
                    rule_id, mode, channel_id, author_id, event_type, expires_at, reason, created_at
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                ON CONFLICT(rule_id) DO UPDATE SET
                    expires_at = EXCLUDED.expires_at,
                    reason = EXCLUDED.reason
                """,
                rule.rule_id,
                rule.mode,
                rule.channel_id,
                rule.author_id,
                rule.event_type,
                rule.expires_at,
                rule.reason,
                created,
            )
        self._rules_cache = None
        return InboundEventRule(
            rule_id=rule.rule_id,
            mode=rule.mode,
            channel_id=rule.channel_id,
            author_id=rule.author_id,
            event_type=rule.event_type,
            expires_at=rule.expires_at,
            reason=rule.reason,
            created_at=created,
        )

    async def remove_inbound_rule(self, rule_id: str) -> bool:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            status = await conn.execute("DELETE FROM pi_bridge.pi_bridge_inbound_rules WHERE rule_id = $1", rule_id)
        self._rules_cache = None
        return status != "DELETE 0"

    async def list_inbound_rules(
        self,
        *,
        now: datetime | None = None,
        include_expired: bool = False,
    ) -> list[InboundEventRule]:
        current = now or utc_now()
        if self._rules_cache is None:
            pool = self._require_pool()
            async with pool.acquire() as conn:
                rows = await conn.fetch("SELECT * FROM pi_bridge.pi_bridge_inbound_rules ORDER BY created_at ASC")
            self._rules_cache = [self._row_to_inbound_rule(row) for row in rows]
        if include_expired:
            return list(self._rules_cache)
        return [
            rule
            for rule in self._rules_cache
            if rule.expires_at is None or rule.expires_at > current
        ]

    async def get_debounce_config(self) -> DebounceConfig:
        if self._debounce_cache is not None:
            return self._debounce_cache
        pool = self._require_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT sender_cooldown_seconds, channel_max_per_minute FROM pi_bridge.pi_bridge_debounce_config WHERE id = 'default'"
            )
        if row is None:
            self._debounce_cache = DebounceConfig()
        else:
            self._debounce_cache = DebounceConfig(
                sender_cooldown_seconds=int(row["sender_cooldown_seconds"]),
                channel_max_per_minute=int(row["channel_max_per_minute"]),
            )
        return self._debounce_cache

    async def set_debounce_config(self, config: DebounceConfig) -> DebounceConfig:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO pi_bridge.pi_bridge_debounce_config (id, sender_cooldown_seconds, channel_max_per_minute)
                VALUES ('default', $1, $2)
                ON CONFLICT(id) DO UPDATE SET
                    sender_cooldown_seconds = EXCLUDED.sender_cooldown_seconds,
                    channel_max_per_minute = EXCLUDED.channel_max_per_minute
                """,
                config.sender_cooldown_seconds,
                config.channel_max_per_minute,
            )
        self._debounce_cache = config
        return config

    async def check_and_record_dispatch(
        self,
        author_id: str,
        channel_id: str,
        *,
        is_dm: bool,
        now: datetime | None = None,
    ) -> tuple[bool, str | None]:
        cfg = await self.get_debounce_config()
        ts = (now or utc_now()).timestamp()
        if is_dm:
            return True, None

        sender_key = f"{channel_id}:{author_id}"
        if cfg.sender_cooldown_seconds > 0:
            last_ts = self._sender_last_wake.get(sender_key)
            if last_ts is not None and (ts - last_ts) < cfg.sender_cooldown_seconds:
                return False, "sender_cooldown"

        chan_window = self._channel_wake_windows.setdefault(channel_id, deque())
        cutoff = ts - 60.0
        while chan_window and chan_window[0] <= cutoff:
            chan_window.popleft()
        if len(chan_window) >= cfg.channel_max_per_minute:
            return False, "channel_rate_cap"

        self._sender_last_wake[sender_key] = ts
        chan_window.append(ts)
        return True, None

    async def record_verified_owner_dm(
        self,
        user_id: str,
        dm_channel_id: str,
        message_id: str,
        *,
        now: datetime | None = None,
    ) -> None:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO pi_bridge.pi_bridge_owner_dm_state (user_id, dm_channel_id, last_message_id, verified_at)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT(user_id) DO UPDATE SET
                    dm_channel_id = EXCLUDED.dm_channel_id,
                    last_message_id = EXCLUDED.last_message_id,
                    verified_at = EXCLUDED.verified_at
                """,
                user_id,
                dm_channel_id,
                message_id,
                now or utc_now(),
            )

    async def get_verified_owner_dm(self, user_id: str) -> OwnerDmState | None:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT user_id, dm_channel_id, last_message_id, verified_at FROM pi_bridge.pi_bridge_owner_dm_state WHERE user_id = $1",
                user_id,
            )
        if row is None:
            return None
        return OwnerDmState(
            user_id=row["user_id"],
            dm_channel_id=row["dm_channel_id"],
            last_message_id=row["last_message_id"],
            verified_at=row["verified_at"],
        )

    @staticmethod
    def _row_to_inbound_rule(row: sqlite3.Row) -> InboundEventRule:
        return InboundEventRule(
            rule_id=row["rule_id"],
            mode=row["mode"],
            channel_id=row["channel_id"],
            author_id=row["author_id"],
            event_type=row["event_type"],
            expires_at=_iso_to_dt(row["expires_at"]),
            reason=row["reason"],
            created_at=_iso_to_dt(row["created_at"]),
        )

    async def upsert_inbound_rule(self, rule: InboundEventRule) -> InboundEventRule:
        conn = self._require_conn()
        created = rule.created_at or utc_now()
        conn.execute(
            """
            INSERT INTO pi_bridge_inbound_rules (
                rule_id, mode, channel_id, author_id, event_type, expires_at, reason, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(rule_id) DO UPDATE SET
                expires_at = excluded.expires_at,
                reason = excluded.reason
            """,
            (
                rule.rule_id,
                rule.mode,
                rule.channel_id,
                rule.author_id,
                rule.event_type,
                _dt_to_iso(rule.expires_at),
                rule.reason,
                _dt_to_iso(created),
            ),
        )
        conn.commit()
        self._rules_cache = None
        return InboundEventRule(
            rule_id=rule.rule_id,
            mode=rule.mode,
            channel_id=rule.channel_id,
            author_id=rule.author_id,
            event_type=rule.event_type,
            expires_at=rule.expires_at,
            reason=rule.reason,
            created_at=created,
        )

    async def remove_inbound_rule(self, rule_id: str) -> bool:
        conn = self._require_conn()
        cur = conn.execute("DELETE FROM pi_bridge_inbound_rules WHERE rule_id = ?", (rule_id,))
        conn.commit()
        self._rules_cache = None
        return cur.rowcount > 0

    async def list_inbound_rules(
        self,
        *,
        now: datetime | None = None,
        include_expired: bool = False,
    ) -> list[InboundEventRule]:
        current = now or utc_now()
        if self._rules_cache is None:
            conn = self._require_conn()
            rows = conn.execute("SELECT * FROM pi_bridge_inbound_rules ORDER BY created_at ASC").fetchall()
            self._rules_cache = [self._row_to_inbound_rule(row) for row in rows]
        if include_expired:
            return list(self._rules_cache)
        return [
            rule
            for rule in self._rules_cache
            if rule.expires_at is None or rule.expires_at > current
        ]

    async def get_debounce_config(self) -> DebounceConfig:
        if self._debounce_cache is not None:
            return self._debounce_cache
        conn = self._require_conn()
        row = conn.execute(
            "SELECT sender_cooldown_seconds, channel_max_per_minute FROM pi_bridge_debounce_config WHERE id = 'default'"
        ).fetchone()
        if row is None:
            self._debounce_cache = DebounceConfig()
        else:
            self._debounce_cache = DebounceConfig(
                sender_cooldown_seconds=int(row["sender_cooldown_seconds"]),
                channel_max_per_minute=int(row["channel_max_per_minute"]),
            )
        return self._debounce_cache

    async def set_debounce_config(self, config: DebounceConfig) -> DebounceConfig:
        conn = self._require_conn()
        conn.execute(
            """
            INSERT INTO pi_bridge_debounce_config (id, sender_cooldown_seconds, channel_max_per_minute)
            VALUES ('default', ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                sender_cooldown_seconds = excluded.sender_cooldown_seconds,
                channel_max_per_minute = excluded.channel_max_per_minute
            """,
            (config.sender_cooldown_seconds, config.channel_max_per_minute),
        )
        conn.commit()
        self._debounce_cache = config
        return config

    async def check_and_record_dispatch(
        self,
        author_id: str,
        channel_id: str,
        *,
        is_dm: bool,
        bypass_sender_cooldown: bool = False,
        now: datetime | None = None,
    ) -> tuple[bool, str | None]:
        cfg = await self.get_debounce_config()
        ts = (now or utc_now()).timestamp()
        if is_dm:
            return True, None

        sender_key = f"{channel_id}:{author_id}"
        if not bypass_sender_cooldown and cfg.sender_cooldown_seconds > 0:
            last_ts = self._sender_last_wake.get(sender_key)
            if last_ts is not None and (ts - last_ts) < cfg.sender_cooldown_seconds:
                return False, "sender_cooldown"

        chan_window = self._channel_wake_windows.setdefault(channel_id, deque())
        cutoff = ts - 60.0
        while chan_window and chan_window[0] <= cutoff:
            chan_window.popleft()
        if len(chan_window) >= cfg.channel_max_per_minute:
            return False, "channel_rate_cap"

        if not bypass_sender_cooldown:
            self._sender_last_wake[sender_key] = ts
        chan_window.append(ts)
        return True, None

    async def record_verified_owner_dm(
        self,
        user_id: str,
        dm_channel_id: str,
        message_id: str,
        *,
        bot_user_id: str | None = None,
        now: datetime | None = None,
    ) -> None:
        conn = self._require_conn()
        conn.execute(
            """
            INSERT INTO pi_bridge_owner_dm_state (user_id, dm_channel_id, last_message_id, verified_at, bot_user_id)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                dm_channel_id = excluded.dm_channel_id,
                last_message_id = excluded.last_message_id,
                verified_at = excluded.verified_at,
                bot_user_id = excluded.bot_user_id
            """,
            (user_id, dm_channel_id, message_id, _dt_to_iso(now or utc_now()), bot_user_id),
        )
        conn.commit()

    async def get_verified_owner_dm(self, user_id: str) -> OwnerDmState | None:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT user_id, dm_channel_id, last_message_id, verified_at, bot_user_id FROM pi_bridge_owner_dm_state WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if row is None:
            return None
        verified_at = _iso_to_dt(row["verified_at"])
        assert verified_at is not None
        return OwnerDmState(
            user_id=row["user_id"],
            dm_channel_id=row["dm_channel_id"],
            last_message_id=row["last_message_id"],
            verified_at=verified_at,
            bot_user_id=row["bot_user_id"],
        )


class PostgresBridgeStore:
    """Explicit PostgreSQL store for production across redeploys (uses PI_DATABASE_URL only)."""

    def __init__(self, database_url: str) -> None:
        self._database_url = database_url
        self._pool: Any = None
        self._rate_windows: dict[str, deque[float]] = {}
        self._sender_last_wake: dict[str, float] = {}
        self._channel_wake_windows: dict[str, deque[float]] = {}
        self._rules_cache: list[InboundEventRule] | None = None
        self._debounce_cache: DebounceConfig | None = None

    async def connect(self) -> None:
        import asyncpg  # lazy import so offline SQLite mode works without asyncpg

        self._pool = await asyncpg.create_pool(
            self._database_url,
            min_size=0,
            max_size=2,
            statement_cache_size=0,
        )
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
    def _decode_payload(raw: Any) -> dict[str, Any]:
        if isinstance(raw, str):
            data = json.loads(raw)
        elif isinstance(raw, dict):
            data = raw
        else:
            raise TypeError(f"Unexpected payload_json type: {type(raw).__name__}")
        assert isinstance(data, dict)
        return data

    @staticmethod
    def _verification_key(principal: str, callback_url: str) -> str:
        return hashlib.sha256(f"{principal}\0{callback_url}".encode("utf-8")).hexdigest()

    @classmethod
    def _row_to_subscription(cls, row: Any) -> SubscriptionRecord:
        payload = cls._decode_payload(row["payload_json"])
        return SubscriptionRecord(
            id=row["record_key"],
            principal=payload["principal"],
            event_name=payload["event_name"],
            arguments=payload["arguments"],
            arguments_json=canonical_json(payload["arguments"]),
            callback_url=payload["callback_url"],
            signing_secret=payload["signing_secret"],
            previous_secret=payload.get("previous_secret"),
            previous_secret_expires_at=_iso_to_dt(payload.get("previous_secret_expires_at")),
            expires_at=row["expires_at"],
        )

    async def upsert_subscription(self, record: SubscriptionRecord) -> SubscriptionRecord:
        pool = self._require_pool()
        payload_json = canonical_json(
            {
                "principal": record.principal,
                "event_name": record.event_name,
                "arguments": record.arguments,
                "callback_url": record.callback_url,
                "signing_secret": record.signing_secret,
                "previous_secret": record.previous_secret,
                "previous_secret_expires_at": _dt_to_iso(record.previous_secret_expires_at),
            }
        )
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO pi_bridge.state (kind, record_key, payload_json, expires_at, updated_at)
                VALUES ('subscription', $1, $2::jsonb, $3, NOW())
                ON CONFLICT(kind, record_key) DO UPDATE SET
                    payload_json = EXCLUDED.payload_json,
                    expires_at = EXCLUDED.expires_at,
                    updated_at = NOW()
                """,
                record.id,
                payload_json,
                record.expires_at,
            )
        return record

    async def get_subscription(self, sub_id: str) -> SubscriptionRecord | None:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT record_key, payload_json, expires_at FROM pi_bridge.state WHERE kind = 'subscription' AND record_key = $1",
                sub_id,
            )
        return self._row_to_subscription(row) if row is not None else None

    async def delete_subscription(
        self,
        principal: str,
        event_name: str,
        arguments_json: str,
        callback_url: str,
    ) -> bool:
        sub_id = compute_subscription_id(
            principal,
            callback_url,
            event_name,
            json.loads(arguments_json),
        )
        pool = self._require_pool()
        async with pool.acquire() as conn:
            status = await conn.execute(
                "DELETE FROM pi_bridge.state WHERE kind = 'subscription' AND record_key = $1",
                sub_id,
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
                SELECT record_key, payload_json, expires_at FROM pi_bridge.state
                WHERE kind = 'subscription' AND (expires_at IS NULL OR expires_at > $1)
                """,
                current,
            )
        results: list[SubscriptionRecord] = []
        for row in rows:
            rec = self._row_to_subscription(row)
            if rec.event_name == event_name:
                results.append(rec)
        return results

    async def is_callback_verified(
        self,
        principal: str,
        callback_url: str,
        *,
        now: datetime | None = None,
    ) -> bool:
        pool = self._require_pool()
        current = now or utc_now()
        key = self._verification_key(principal, callback_url)
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT expires_at FROM pi_bridge.state WHERE kind = 'verification' AND record_key = $1",
                key,
            )
        return row is not None and row["expires_at"] is not None and row["expires_at"] > current

    async def mark_callback_verified(
        self,
        principal: str,
        callback_url: str,
        verified_until: datetime,
    ) -> None:
        pool = self._require_pool()
        key = self._verification_key(principal, callback_url)
        payload_json = canonical_json({"principal": principal, "callback_url": callback_url})
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO pi_bridge.state (kind, record_key, payload_json, expires_at, updated_at)
                VALUES ('verification', $1, $2::jsonb, $3, NOW())
                ON CONFLICT(kind, record_key) DO UPDATE SET
                    payload_json = EXCLUDED.payload_json,
                    expires_at = EXCLUDED.expires_at,
                    updated_at = NOW()
                """,
                key,
                payload_json,
                verified_until,
            )

    async def set_mute_rule(self, rule: MuteRule) -> None:
        pool = self._require_pool()
        payload_json = canonical_json(
            {
                "user_id": rule.user_id,
                "guild_id": rule.guild_id,
                "channel_id": rule.channel_id,
                "reason": rule.reason,
            }
        )
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO pi_bridge.state (kind, record_key, payload_json, expires_at, updated_at)
                VALUES ('mute', $1, $2::jsonb, $3, NOW())
                ON CONFLICT(kind, record_key) DO UPDATE SET
                    payload_json = EXCLUDED.payload_json,
                    expires_at = EXCLUDED.expires_at,
                    updated_at = NOW()
                """,
                rule.scope_key,
                payload_json,
                rule.muted_until,
            )

    async def clear_mute_rule(self, scope_key: str) -> bool:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            status = await conn.execute(
                "DELETE FROM pi_bridge.state WHERE kind = 'mute' AND record_key = $1",
                scope_key,
            )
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
                SELECT payload_json FROM pi_bridge.state
                WHERE kind = 'mute' AND expires_at > $1
                """,
                current,
            )
        for row in rows:
            payload = self._decode_payload(row["payload_json"])
            if payload.get("user_id") != user_id:
                continue
            if payload.get("guild_id") is not None and payload.get("guild_id") != guild_id:
                continue
            if payload.get("channel_id") is not None and payload.get("channel_id") != channel_id:
                continue
            return True
        return False

    async def set_rate_limit_rule(self, rule: RateLimitRule) -> None:
        pool = self._require_pool()
        payload_json = canonical_json(
            {"max_events": rule.max_events, "window_seconds": rule.window_seconds}
        )
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO pi_bridge.state (kind, record_key, payload_json, expires_at, updated_at)
                VALUES ('rate_limit', $1, $2::jsonb, NULL, NOW())
                ON CONFLICT(kind, record_key) DO UPDATE SET
                    payload_json = EXCLUDED.payload_json,
                    updated_at = NOW()
                """,
                rule.scope_key,
                payload_json,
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
                "SELECT payload_json FROM pi_bridge.state WHERE kind = 'rate_limit' AND record_key = $1",
                scope_key,
            )
        if row is None:
            return True
        payload = self._decode_payload(row["payload_json"])
        max_events = int(payload["max_events"])
        window_seconds = int(payload["window_seconds"])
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

    @classmethod
    def _row_to_inbound_rule(cls, row: Any) -> InboundEventRule:
        payload = cls._decode_payload(row["payload_json"])
        return InboundEventRule(
            rule_id=row["record_key"],
            mode=payload["mode"],
            channel_id=payload.get("channel_id"),
            author_id=payload.get("author_id"),
            event_type=payload["event_type"],
            expires_at=row["expires_at"],
            reason=payload.get("reason"),
            created_at=_iso_to_dt(payload.get("created_at")),
        )

    async def upsert_inbound_rule(self, rule: InboundEventRule) -> InboundEventRule:
        pool = self._require_pool()
        created = rule.created_at or utc_now()
        payload_json = canonical_json(
            {
                "mode": rule.mode,
                "channel_id": rule.channel_id,
                "author_id": rule.author_id,
                "event_type": rule.event_type,
                "reason": rule.reason,
                "created_at": _dt_to_iso(created),
            }
        )
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO pi_bridge.state (kind, record_key, payload_json, expires_at, updated_at)
                VALUES ('inbound_rule', $1, $2::jsonb, $3, NOW())
                ON CONFLICT(kind, record_key) DO UPDATE SET
                    payload_json = EXCLUDED.payload_json,
                    expires_at = EXCLUDED.expires_at,
                    updated_at = NOW()
                """,
                rule.rule_id,
                payload_json,
                rule.expires_at,
            )
        saved = InboundEventRule(
            rule_id=rule.rule_id,
            mode=rule.mode,
            channel_id=rule.channel_id,
            author_id=rule.author_id,
            event_type=rule.event_type,
            expires_at=rule.expires_at,
            reason=rule.reason,
            created_at=created,
        )
        if self._rules_cache is not None:
            self._rules_cache = [r for r in self._rules_cache if r.rule_id != saved.rule_id] + [saved]
        return saved

    async def remove_inbound_rule(self, rule_id: str) -> bool:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            status = await conn.execute(
                "DELETE FROM pi_bridge.state WHERE kind = 'inbound_rule' AND record_key = $1",
                rule_id,
            )
        if self._rules_cache is not None:
            self._rules_cache = [r for r in self._rules_cache if r.rule_id != rule_id]
        return status != "DELETE 0"

    async def list_inbound_rules(
        self,
        *,
        now: datetime | None = None,
        include_expired: bool = False,
    ) -> list[InboundEventRule]:
        current = now or utc_now()
        if self._rules_cache is None:
            pool = self._require_pool()
            async with pool.acquire() as conn:
                rows = await conn.fetch(
                    "SELECT record_key, payload_json, expires_at FROM pi_bridge.state WHERE kind = 'inbound_rule' ORDER BY updated_at ASC"
                )
            self._rules_cache = [self._row_to_inbound_rule(row) for row in rows]
        if include_expired:
            return list(self._rules_cache)
        return [
            rule
            for rule in self._rules_cache
            if rule.expires_at is None or rule.expires_at > current
        ]

    async def get_debounce_config(self) -> DebounceConfig:
        if self._debounce_cache is not None:
            return self._debounce_cache
        pool = self._require_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT payload_json FROM pi_bridge.state WHERE kind = 'debounce' AND record_key = 'default'"
            )
        if row is None:
            self._debounce_cache = DebounceConfig()
        else:
            payload = self._decode_payload(row["payload_json"])
            self._debounce_cache = DebounceConfig(
                sender_cooldown_seconds=int(payload["sender_cooldown_seconds"]),
                channel_max_per_minute=int(payload["channel_max_per_minute"]),
            )
        return self._debounce_cache

    async def set_debounce_config(self, config: DebounceConfig) -> DebounceConfig:
        pool = self._require_pool()
        payload_json = canonical_json(
            {
                "sender_cooldown_seconds": config.sender_cooldown_seconds,
                "channel_max_per_minute": config.channel_max_per_minute,
            }
        )
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO pi_bridge.state (kind, record_key, payload_json, expires_at, updated_at)
                VALUES ('debounce', 'default', $1::jsonb, NULL, NOW())
                ON CONFLICT(kind, record_key) DO UPDATE SET
                    payload_json = EXCLUDED.payload_json,
                    updated_at = NOW()
                """,
                payload_json,
            )
        self._debounce_cache = config
        return config

    async def check_and_record_dispatch(
        self,
        author_id: str,
        channel_id: str,
        *,
        is_dm: bool,
        bypass_sender_cooldown: bool = False,
        now: datetime | None = None,
    ) -> tuple[bool, str | None]:
        cfg = await self.get_debounce_config()
        ts = (now or utc_now()).timestamp()
        if is_dm:
            return True, None

        sender_key = f"{channel_id}:{author_id}"
        if not bypass_sender_cooldown and cfg.sender_cooldown_seconds > 0:
            last_ts = self._sender_last_wake.get(sender_key)
            if last_ts is not None and (ts - last_ts) < cfg.sender_cooldown_seconds:
                return False, "sender_cooldown"

        chan_window = self._channel_wake_windows.setdefault(channel_id, deque())
        cutoff = ts - 60.0
        while chan_window and chan_window[0] <= cutoff:
            chan_window.popleft()
        if len(chan_window) >= cfg.channel_max_per_minute:
            return False, "channel_rate_cap"

        if not bypass_sender_cooldown:
            self._sender_last_wake[sender_key] = ts
        chan_window.append(ts)
        return True, None

    async def record_verified_owner_dm(
        self,
        user_id: str,
        dm_channel_id: str,
        message_id: str,
        *,
        bot_user_id: str | None = None,
        now: datetime | None = None,
    ) -> None:
        pool = self._require_pool()
        verified_at = now or utc_now()
        payload_json = canonical_json(
            {
                "dm_channel_id": dm_channel_id,
                "last_message_id": message_id,
                "verified_at": _dt_to_iso(verified_at),
                "bot_user_id": bot_user_id,
            }
        )
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO pi_bridge.state (kind, record_key, payload_json, expires_at, updated_at)
                VALUES ('owner_dm', $1, $2::jsonb, NULL, NOW())
                ON CONFLICT(kind, record_key) DO UPDATE SET
                    payload_json = EXCLUDED.payload_json,
                    updated_at = NOW()
                """,
                user_id,
                payload_json,
            )

    async def get_verified_owner_dm(self, user_id: str) -> OwnerDmState | None:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT record_key, payload_json FROM pi_bridge.state WHERE kind = 'owner_dm' AND record_key = $1",
                user_id,
            )
        if row is None:
            return None
        payload = self._decode_payload(row["payload_json"])
        verified_at = _iso_to_dt(payload["verified_at"])
        assert verified_at is not None
        return OwnerDmState(
            user_id=row["record_key"],
            dm_channel_id=payload["dm_channel_id"],
            last_message_id=payload["last_message_id"],
            verified_at=verified_at,
            bot_user_id=payload.get("bot_user_id"),
        )
