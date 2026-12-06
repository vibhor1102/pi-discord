-- Migrate roster_watcher_config from one-clan-per-guild (guild_id PK)
-- to multi-clan authoritative management ((guild_id, clan_tag) PK).
DO $$
DECLARE
    pk_cols INTEGER;
BEGIN
    SELECT array_length(conkey, 1)
    INTO pk_cols
    FROM pg_constraint
    WHERE conrelid = 'roster_watcher_config'::regclass
      AND contype = 'p';

    IF pk_cols = 1 THEN
        DELETE FROM roster_watcher_config
        WHERE clan_tag IS NULL OR btrim(clan_tag) = '';

        ALTER TABLE roster_watcher_config
            ALTER COLUMN clan_tag SET NOT NULL;

        ALTER TABLE roster_watcher_config
            DROP CONSTRAINT roster_watcher_config_pkey;

        ALTER TABLE roster_watcher_config
            ADD PRIMARY KEY (guild_id, clan_tag);
    END IF;
END
$$;
