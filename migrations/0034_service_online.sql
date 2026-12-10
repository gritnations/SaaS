-- 0034: a service can be marked as online.
--
-- Forward-only. Apply once, after 0033, as the database owner. Apply it before deploying code that reads the column.
--
--     * services: online. Every existing service starts as not online, so nothing changes for existing businesses.
--
-- The API role already reads and writes services, so no grant changes.
--
-- Everything, including the ledger row, is in one DO block, so it succeeds or fails together whichever tool
-- applies the file.

DO $$
BEGIN
    ALTER TABLE services
        ADD COLUMN online boolean NOT NULL DEFAULT false;

    INSERT INTO schema_migrations (version) VALUES ('0034_service_online');
END
$$;
