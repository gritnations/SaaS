-- 0027: staff who work under a business, invitations to join, and who did what.
--
-- Forward-only. Apply once, after 0026, as the database owner.
--
-- An owner invites up to two staff by email. Each staff member has four switches, all off until the owner turns them
-- on: adding bookings, cancelling and refunding, requesting online payment, and managing days off. Staff are members
-- of one business only, as every account already is.
--
--     * business_members: role now accepts 'staff'. member_id is the identifier the owner pages use for a member, so
--       the sign-in account identifier is never sent to a browser. The four can_* columns are the switches. A
--       business has exactly one owner row.
--     * team_invitations: one row per invitation. Only a hash of the link's secret is stored, never the secret.
--       An invitation is pending until it is accepted, cancelled, or its staff member is removed; it expires
--       when expires_at passes. One pending invitation per business and address.
--     * bookings: who added a booking and who cancelled it, kept as the account identifier and the name at the
--       time, so the history stays readable after a staff member is removed. cancelled_by accepts 'staff'.
--     * email_log: accepts the invitation email, the email to the owner about a staff cancel, and the 'staff' role.
--
-- The API role may now also change the four switches of a business member and delete members (to remove staff), and
-- it reads and writes invitations. It cannot change a member's role, account or business. An invitation counts how
-- many times it was sent again in the current day, so sending again cannot be used to email an address without
-- limit. Nothing here is readable through the public data roles.
--
-- Everything, including the ledger row, is in one DO block, so it succeeds or fails together whichever tool
-- applies the file.

DO $$
BEGIN
    ALTER TABLE business_members DROP CONSTRAINT business_members_role_check;
    ALTER TABLE business_members
        ADD CONSTRAINT business_members_role_check CHECK (role IN ('owner', 'staff')),
        ADD COLUMN member_id           uuid    NOT NULL DEFAULT gen_random_uuid(),
        ADD COLUMN can_add_bookings    boolean NOT NULL DEFAULT false,
        ADD COLUMN can_cancel_refund   boolean NOT NULL DEFAULT false,
        ADD COLUMN can_request_payment boolean NOT NULL DEFAULT false,
        ADD COLUMN can_manage_days_off boolean NOT NULL DEFAULT false;
    CREATE UNIQUE INDEX business_members_member_id ON business_members (member_id);
    CREATE UNIQUE INDEX business_members_one_owner ON business_members (business_id) WHERE role = 'owner';

    CREATE TABLE team_invitations (
        id          uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
        business_id uuid        NOT NULL REFERENCES businesses (id),
        email       text        NOT NULL CHECK (length(email) BETWEEN 3 AND 254 AND email = lower(email)),
        name        text        NOT NULL CHECK (length(name) BETWEEN 1 AND 100),
        token_hash  bytea       NOT NULL UNIQUE CHECK (length(token_hash) = 32),
        status      text        NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'accepted', 'cancelled', 'removed')),
        created_at  timestamptz NOT NULL DEFAULT now(),
        sent_at     timestamptz NOT NULL DEFAULT now(),
        expires_at  timestamptz NOT NULL,
        resends       integer     NOT NULL DEFAULT 0 CHECK (resends >= 0),
        resends_since timestamptz NOT NULL DEFAULT now(),
        accepted_by uuid,
        accepted_at timestamptz,
        CONSTRAINT team_invitations_accepted_has_account CHECK (
            status NOT IN ('accepted', 'removed') OR (accepted_by IS NOT NULL AND accepted_at IS NOT NULL)
        )
    );
    CREATE UNIQUE INDEX team_invitations_one_pending ON team_invitations (business_id, email) WHERE status = 'pending';
    CREATE INDEX team_invitations_email_idx ON team_invitations (email) WHERE status IN ('pending', 'accepted');
    CREATE INDEX team_invitations_business_idx ON team_invitations (business_id, created_at);

    ALTER TABLE team_invitations ENABLE ROW LEVEL SECURITY;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        REVOKE ALL ON team_invitations FROM anon;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        REVOKE ALL ON team_invitations FROM authenticated;
    END IF;
    GRANT SELECT, INSERT, UPDATE ON team_invitations TO app_api;
    GRANT UPDATE (can_add_bookings, can_cancel_refund, can_request_payment, can_manage_days_off)
        ON business_members TO app_api;
    GRANT DELETE ON business_members TO app_api;

    ALTER TABLE bookings
        ADD COLUMN created_by        uuid,
        ADD COLUMN created_by_name   text CHECK (created_by_name IS NULL OR length(created_by_name) BETWEEN 1 AND 100),
        ADD COLUMN cancelled_by_user uuid,
        ADD COLUMN cancelled_by_name text CHECK (cancelled_by_name IS NULL OR length(cancelled_by_name) BETWEEN 1 AND 100);
    ALTER TABLE bookings DROP CONSTRAINT bookings_cancelled_by_check;
    ALTER TABLE bookings
        ADD CONSTRAINT bookings_cancelled_by_check CHECK (cancelled_by IS NULL OR cancelled_by IN ('customer', 'owner', 'staff'));

    ALTER TABLE email_log DROP CONSTRAINT email_log_kind_check;
    ALTER TABLE email_log
        ADD CONSTRAINT email_log_kind_check CHECK (
            kind IN ('confirmed', 'cancelled', 'moved', 'reminder', 'reminder_early',
                     'trial_started', 'trial_ending', 'trial_ended', 'team_invite')
        );
    ALTER TABLE email_log DROP CONSTRAINT email_log_recipient_role_check;
    ALTER TABLE email_log
        ADD CONSTRAINT email_log_recipient_role_check CHECK (recipient_role IN ('customer', 'owner', 'staff'));

    INSERT INTO schema_migrations (version) VALUES ('0027_team_access');
END
$$;
