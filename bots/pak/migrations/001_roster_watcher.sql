-- Roster Watcher schema (guild- and clan-scoped)
CREATE TABLE IF NOT EXISTS roster_watcher_config (
    guild_id BIGINT PRIMARY KEY,
    clan_tag TEXT,
    clan_name TEXT,
    alert_channel_id BIGINT,
    enabled BOOLEAN NOT NULL DEFAULT FALSE,
    setup_completed BOOLEAN NOT NULL DEFAULT FALSE,
    seeded_at TIMESTAMPTZ,
    last_polled_at TIMESTAMPTZ,
    updated_by BIGINT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE roster_watcher_config
    ADD COLUMN IF NOT EXISTS setup_completed BOOLEAN NOT NULL DEFAULT FALSE;

CREATE TABLE IF NOT EXISTS roster_watcher_members (
    guild_id BIGINT NOT NULL,
    clan_tag TEXT NOT NULL,
    player_tag TEXT NOT NULL,
    player_name TEXT NOT NULL,
    town_hall INTEGER,
    role TEXT,
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (guild_id, clan_tag, player_tag)
);

CREATE TABLE IF NOT EXISTS roster_watcher_allowlist (
    guild_id BIGINT NOT NULL,
    clan_tag TEXT NOT NULL,
    player_tag TEXT NOT NULL,
    player_name TEXT,
    added_by BIGINT,
    added_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (guild_id, clan_tag, player_tag)
);
