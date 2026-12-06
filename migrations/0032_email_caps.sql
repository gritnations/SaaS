-- 0032: a monthly cap on the customer emails each plan may send.
--
-- Forward-only. Apply once, after 0031, as the database owner.
--
--     * email_caps: the most customer emails one business on each plan may send in a calendar month (UTC). The
--       platform owner changes the figures through a protected endpoint; no release is needed. The figures put
--       here are placeholders until real ones are agreed.
--     * email_usage: how many customer emails a business has sent this month, and which warnings it has had. One
--       row per business per month, made by the first email sent. It is removed with its business.
--     * email_log: accepts the two warning emails to the owner.
--
-- Every customer email counts. Only reminders stop at the cap; confirmations, cancellations and the rest are
-- always sent. The API role may read and change the caps and read and change usage, and nothing more.
--
-- Everything, including the ledger row, is in one DO block, so it succeeds or fails together whichever tool
-- applies the file.

DO $$
BEGIN
    ALTER TABLE email_log DROP CONSTRAINT email_log_kind_check;
    ALTER TABLE email_log
        ADD CONSTRAINT email_log_kind_check CHECK (
            kind IN ('confirmed', 'cancelled', 'moved', 'reminder', 'reminder_early',
                     'trial_started', 'trial_ending', 'trial_ended', 'team_invite',
                     'payment_link', 'hold_released', 'late_payment',
                     'payments_stopped', 'payments_started', 'reminder_test',
                     'email_cap_warning', 'email_cap_reached')
        );

    CREATE TABLE email_caps (
        plan          text        PRIMARY KEY CHECK (plan IN ('free', 'starter', 'pro')),
        monthly_limit integer     NOT NULL CHECK (monthly_limit BETWEEN 0 AND 1000000),
        updated_at    timestamptz NOT NULL DEFAULT now()
    );
    INSERT INTO email_caps (plan, monthly_limit) VALUES ('free', 100), ('starter', 500), ('pro', 2000);

    CREATE TABLE email_usage (
        business_id    uuid        NOT NULL REFERENCES businesses (id) ON DELETE CASCADE,
        month          date        NOT NULL CHECK (month = date_trunc('month', month)::date),
        sent           integer     NOT NULL DEFAULT 0 CHECK (sent >= 0),
        warned_near    boolean     NOT NULL DEFAULT false,
        warned_reached boolean     NOT NULL DEFAULT false,
        PRIMARY KEY (business_id, month)
    );

    ALTER TABLE email_caps ENABLE ROW LEVEL SECURITY;
    ALTER TABLE email_usage ENABLE ROW LEVEL SECURITY;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        REVOKE ALL ON email_caps, email_usage FROM anon;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        REVOKE ALL ON email_caps, email_usage FROM authenticated;
    END IF;
    GRANT SELECT, UPDATE ON email_caps TO app_api;
    GRANT SELECT, INSERT, UPDATE ON email_usage TO app_api;

    INSERT INTO schema_migrations (version) VALUES ('0032_email_caps');
END
$$;
