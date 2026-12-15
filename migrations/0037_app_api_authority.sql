-- 0037: tighten what the API's database role may do.
--
-- Forward-only. Apply once, after 0036, as the database owner.
--
--     * app_api is set to NOINHERIT. It is a member of no role; this is the default for any grant made to it later,
--       so a role granted by mistake does not give it those privileges without a SET ROLE.
--     * UPDATE on businesses is narrowed from the whole row to the columns the code changes (read from the SQL in
--       booking/). The identifier, the public address (slug), the time zone, the currency and every column the code
--       never changes can no longer be changed by the API's role.
--
-- A later migration that adds a businesses column the API must change has to grant UPDATE on that column.
-- DATABASE_AUTHORITY.md lists the privileges and the reason for each.
--
-- Everything, including the ledger row, is in one DO block, so it succeeds or fails together whichever tool
-- applies the file.

DO $$
BEGIN
    ALTER ROLE app_api NOINHERIT;

    REVOKE UPDATE ON businesses FROM app_api;
    GRANT UPDATE (
        -- Settings the owner edits.
        name, break_minutes, notice_minutes, window_days, cancel_cutoff_minutes, move_cutoff_minutes,
        contact_email, meeting_link, public_address, public_phone, public_email,
        -- Reminder settings.
        reminder_day_enabled, reminder_early_enabled, reminder_early_hours, reminder_note, reminder_heading,
        reminder_intro,
        -- Set-up steps.
        services_checked_at, hours_checked_at, link_shared_at, setup_hidden,
        -- Online payments.
        payments_enabled, pay_online, pay_at_venue, payment_account_id,
        -- Paid plan, set from verified billing events.
        plan, plan_status, plan_ends_at, billing_subscription_id, billing_customer_id
    ) ON businesses TO app_api;

    INSERT INTO schema_migrations (version) VALUES ('0037_app_api_authority');
END
$$;
