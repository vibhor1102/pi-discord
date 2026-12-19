-- Additive, idempotent migration to allow up to 3 OR-matched required roles per giveaway.
ALTER TABLE pak_giveaway.giveaways
    ADD COLUMN IF NOT EXISTS required_role_ids BIGINT[] NOT NULL DEFAULT '{}'::BIGINT[];

UPDATE pak_giveaway.giveaways
SET required_role_ids = ARRAY[required_role_id]
WHERE required_role_id IS NOT NULL
  AND cardinality(required_role_ids) = 0;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'chk_pak_giveaway_required_role_ids_len'
          AND conrelid = 'pak_giveaway.giveaways'::regclass
    ) THEN
        ALTER TABLE pak_giveaway.giveaways
            ADD CONSTRAINT chk_pak_giveaway_required_role_ids_len
            CHECK (cardinality(required_role_ids) <= 3);
    END IF;
END
$$;
