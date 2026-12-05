-- Independent PostgreSQL schema for pi_bridge.
-- Single private table `pi_bridge.state` (separate from PAK's `public` schema).

CREATE SCHEMA IF NOT EXISTS pi_bridge;

CREATE TABLE IF NOT EXISTS pi_bridge.state (
    kind TEXT NOT NULL,
    record_key TEXT NOT NULL,
    payload_json JSONB NOT NULL,
    expires_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (kind, record_key)
);

CREATE INDEX IF NOT EXISTS idx_pi_bridge_state_kind_expires
    ON pi_bridge.state (kind, expires_at);
