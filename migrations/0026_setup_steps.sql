-- 0026: which dashboard set-up steps a business has confirmed, kept with the business.
--
-- Forward-only. Apply once, after 0025, as the database owner.
--
-- The Today screen's set-up box remembered its ticks in one browser. They now follow the business on every
-- device: when its services and its opening hours were first confirmed, when its booking link was first shared,
-- and whether the box is put away. Existing businesses start with nothing confirmed.
--
--     * businesses: services_checked_at, hours_checked_at, link_shared_at, setup_hidden.
--
-- The API role already reads and updates businesses, so no grant changes.
--
-- Everything, including the ledger row, is in one DO block, so it succeeds or fails together whichever tool
-- applies the file.

DO $$
BEGIN
    ALTER TABLE businesses
        ADD COLUMN services_checked_at timestamptz,
        ADD COLUMN hours_checked_at    timestamptz,
        ADD COLUMN link_shared_at      timestamptz,
        ADD COLUMN setup_hidden        boolean NOT NULL DEFAULT false;

    INSERT INTO schema_migrations (version) VALUES ('0026_setup_steps');
END
$$;
