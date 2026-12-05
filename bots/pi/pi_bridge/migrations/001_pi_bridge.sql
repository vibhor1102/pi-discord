-- Independent PostgreSQL schema for pi_bridge.
-- Do NOT apply automatically to PAK's database; use only with an explicit PI_DATABASE_URL.

CREATE TABLE IF NOT EXISTS pi_bridge_subscriptions (
    id TEXT PRIMARY KEY,
    principal TEXT NOT NULL,
    event_name TEXT NOT NULL,
    arguments_json TEXT NOT NULL,
    callback_url TEXT NOT NULL,
    signing_secret TEXT NOT NULL,
    previous_secret TEXT,
    previous_secret_expires_at TIMESTAMPTZ,
    expires_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_pi_bridge_subscriptions_event
    ON pi_bridge_subscriptions (event_name, expires_at);

CREATE TABLE IF NOT EXISTS pi_bridge_verification_cache (
    principal TEXT NOT NULL,
    callback_url TEXT NOT NULL,
    verified_until TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (principal, callback_url)
);

-- Persistence seam for self-service timed mutes (future UI/commands).
CREATE TABLE IF NOT EXISTS pi_bridge_mute_rules (
    scope_key TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    guild_id TEXT,
    channel_id TEXT,
    muted_until TIMESTAMPTZ NOT NULL,
    reason TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Persistence seam for per-sender rate limits.
CREATE TABLE IF NOT EXISTS pi_bridge_rate_limit_rules (
    scope_key TEXT PRIMARY KEY,
    max_events INTEGER NOT NULL,
    window_seconds INTEGER NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
