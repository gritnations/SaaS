-- 0041: where refunds are recorded, and the only operations that may change them. Nothing uses any of it yet.
--
-- Forward-only. Apply once, after 0040, as the database owner.
--
-- Today a cancellation asks the payment provider for a refund and then writes the outcome on the booking. This
-- migration prepares a different order: the debt is recorded first, in the same transaction as the cancellation,
-- and is closed only when the provider's own list of refunds shows it was paid in full. The live refund path is
-- not changed here: no program calls these operations, both triggers on bookings are created switched off, and the
-- gate says 'legacy', so no debt can be recorded and no request can be prepared.
--
--     * booking_payments: one row per payment that is proven: provider, live or test, account, payment and amount.
--     * refund_obligations: at most one per payment. Closed means the refunds seen add up to the whole payment.
--     * refund_history: what happened to each, added to and never changed.
--     * retained_payment_notices: notices from a provider that could not be applied when they arrived.
--     * refund_gate: one row. 'legacy' today; 'stopped' lets nothing be sent; 'ledger' opens these operations.
--
-- Two roles. refund_ops owns the operations, cannot sign in and does not skip row security, so each operation sees
-- only the business the transaction has named. app_refunds is the login for a later refund worker; it has no
-- password here, so it cannot sign in until one is set by hand outside the repository. app_api and app_refunds hold
-- no right on the five tables, only the right to run the operations named at the end.
--
-- The operations read the business from app.business_id and never set it. Naming the business, after checking the
-- right to act for it, stays with the caller.
--
-- The database knows no provider. It takes three neutral refund states (succeeded, pending, failed); anything else
-- decides nothing. refund_request_forms is empty, so no request can be prepared for any provider until a reviewed
-- migration adds a form that has been proven.
--
-- Everything, including the ledger row, is in one DO block, so it succeeds or fails together whichever tool
-- applies the file.

DO $migration$
DECLARE
    tenant constant text := '(NULLIF(current_setting(''app.business_id'', true), '''')::uuid)';
    item text;
    other text;
    f regprocedure;
BEGIN
    -- Roles belong to the server, not to one database, so they may exist already. If so they must be exactly these.
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'refund_ops') THEN
        CREATE ROLE refund_ops NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_refunds') THEN
        CREATE ROLE app_refunds LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT;
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_roles WHERE rolname IN ('refund_ops', 'app_refunds')
            AND (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls OR rolinherit
                OR rolcanlogin <> (rolname = 'app_refunds'))
    ) THEN
        RAISE EXCEPTION 'refund_ops or app_refunds already exists with other attributes';
    END IF;
    -- PostgreSQL lets the creator of a role grant it, and nothing more. Any other membership would let one login act
    -- as another.
    IF EXISTS (
        SELECT 1 FROM pg_auth_members m
            JOIN pg_roles granted ON granted.oid = m.roleid JOIN pg_roles member ON member.oid = m.member
        WHERE member.rolname IN ('refund_ops', 'app_refunds')
            OR (granted.rolname IN ('refund_ops', 'app_refunds')
                AND (member.rolname <> current_user OR m.inherit_option OR m.set_option))
    ) THEN
        RAISE EXCEPTION 'refund_ops or app_refunds already has a membership';
    END IF;
    GRANT refund_ops TO CURRENT_USER WITH INHERIT FALSE, SET TRUE;

    -- Lets a payment point at its booking and its business together.
    ALTER TABLE bookings ADD CONSTRAINT bookings_business_id_id_key UNIQUE (business_id, id);

    CREATE TABLE booking_payments (
        id           uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
        business_id  uuid        NOT NULL,
        booking_id   uuid        NOT NULL,
        provider     text        NOT NULL CHECK (length(provider) BETWEEN 1 AND 50),
        live         boolean     NOT NULL,
        account_id   text        NOT NULL CHECK (length(account_id) BETWEEN 1 AND 255),
        payment_id   text        NOT NULL CHECK (length(payment_id) BETWEEN 1 AND 255),
        amount_minor integer     NOT NULL CHECK (amount_minor > 0),
        currency     text        NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
        source       text        NOT NULL CHECK (source IN ('payment_notice', 'provider_check')),
        source_id    text        NOT NULL CHECK (length(source_id) BETWEEN 1 AND 255),
        recorded_at  timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT booking_payments_identity_key UNIQUE (provider, live, account_id, payment_id),
        CONSTRAINT booking_payments_amount_key UNIQUE (business_id, id, amount_minor),
        CONSTRAINT booking_payments_booking_fkey
            FOREIGN KEY (business_id, booking_id) REFERENCES bookings (business_id, id)
    );
    CREATE INDEX booking_payments_booking_idx ON booking_payments (business_id, booking_id);

    CREATE TABLE refund_obligations (
        id              uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
        business_id     uuid        NOT NULL,
        payment_row_id  uuid        NOT NULL,
        amount_minor    integer     NOT NULL,
        reason          text        NOT NULL CHECK (
            reason IN ('customer_cancelled', 'business_cancelled', 'late_payment', 'found_by_check')
        ),
        created_at      timestamptz NOT NULL DEFAULT now(),
        state           text        NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'closed')),
        accountable     text        NOT NULL DEFAULT 'worker' CHECK (
            accountable IN ('worker', 'business_owner', 'platform_operator')
        ),
        -- When to look next. It never says who may act.
        next_check_at   timestamptz DEFAULT now(),
        checks          integer     NOT NULL DEFAULT 0,
        -- Who may act, and until when.
        claim_token     uuid,
        claimed_until   timestamptz,
        -- The one automatic request this obligation may ever make.
        request_id      uuid        UNIQUE,
        request_minor   integer     CHECK (request_minor > 0),
        requested_at    timestamptz,
        request_form    text,        -- how the request is written; a repeat must use the same one
        resend_until    timestamptz, -- null: never repeat
        request_outcome text        CHECK (request_outcome IN ('unresolved', 'seen', 'refused')),
        -- The last reliable evidence.
        verdict         text,
        refunded_minor  bigint      NOT NULL DEFAULT 0 CHECK (refunded_minor >= 0),
        pending_minor   bigint      NOT NULL DEFAULT 0 CHECK (pending_minor >= 0),
        verified_at     timestamptz,
        closed_at       timestamptz,
        CONSTRAINT refund_obligations_one_per_payment UNIQUE (payment_row_id),
        CONSTRAINT refund_obligations_payment_fkey FOREIGN KEY (business_id, payment_row_id, amount_minor)
            REFERENCES booking_payments (business_id, id, amount_minor),
        CONSTRAINT refund_obligations_closed_is_paid_in_full CHECK (
            state = 'active' OR (refunded_minor = amount_minor AND verified_at IS NOT NULL AND closed_at IS NOT NULL)
        ),
        CONSTRAINT refund_obligations_active_is_scheduled CHECK (state = 'closed' OR next_check_at IS NOT NULL),
        CONSTRAINT refund_obligations_claim_whole CHECK ((claim_token IS NULL) = (claimed_until IS NULL)),
        CONSTRAINT refund_obligations_request_whole CHECK (
            (request_id IS NULL) = (request_minor IS NULL) AND (request_id IS NULL) = (requested_at IS NULL)
            AND (request_id IS NULL) = (request_form IS NULL) AND (request_id IS NULL) = (request_outcome IS NULL)
        )
    );
    CREATE INDEX refund_obligations_due_idx ON refund_obligations (next_check_at) WHERE next_check_at IS NOT NULL;

    CREATE TABLE refund_history (
        id             bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        business_id    uuid        NOT NULL REFERENCES businesses (id),
        payment_row_id uuid        NOT NULL REFERENCES booking_payments (id),
        obligation_id  uuid        REFERENCES refund_obligations (id),
        at             timestamptz NOT NULL DEFAULT clock_timestamp(),
        login          text        NOT NULL DEFAULT session_user,
        kind           text        NOT NULL CHECK (
            kind IN ('payment_recorded', 'admitted', 'request_recorded', 'request_repeated', 'observed', 'handed_over',
                'closed', 'reopened')
        ),
        detail         jsonb       NOT NULL DEFAULT '{}'
    );
    CREATE INDEX refund_history_observed_idx ON refund_history (payment_row_id, at) WHERE kind = 'observed';

    CREATE TABLE retained_payment_notices (
        id            uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
        provider      text        NOT NULL CHECK (length(provider) BETWEEN 1 AND 50),
        live          boolean     NOT NULL,
        account_id    text,
        event_id      text        NOT NULL CHECK (length(event_id) BETWEEN 1 AND 255),
        kind          text        NOT NULL CHECK (kind IN ('payment', 'refund', 'other')),
        reference     text,
        checkout_id   text,
        payment_id    text,
        amount_minor  integer,
        currency      text,
        reason        text        NOT NULL,
        received_at   timestamptz NOT NULL DEFAULT now(),
        state         text        NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'waiting', 'closed')),
        accountable   text        NOT NULL DEFAULT 'worker' CHECK (
            accountable IN ('worker', 'business_owner', 'platform_operator')
        ),
        business_id   uuid        REFERENCES businesses (id),
        next_check_at timestamptz DEFAULT now(),
        claim_token   uuid,
        claimed_until timestamptz,
        outcome       text,
        closed_at     timestamptz,
        CONSTRAINT retained_payment_notices_identity_key
            UNIQUE NULLS NOT DISTINCT (provider, live, account_id, event_id),
        CONSTRAINT retained_payment_notices_open_is_scheduled CHECK (state = 'closed' OR next_check_at IS NOT NULL),
        CONSTRAINT retained_payment_notices_closed_has_outcome CHECK ((state = 'closed') = (outcome IS NOT NULL))
    );

    CREATE TABLE refund_gate (
        only_row boolean PRIMARY KEY DEFAULT true CHECK (only_row),
        state    text    NOT NULL DEFAULT 'legacy' CHECK (state IN ('legacy', 'stopped', 'ledger'))
    );
    INSERT INTO refund_gate DEFAULT VALUES;

    FOREACH item IN ARRAY ARRAY[
        'booking_payments', 'refund_obligations', 'refund_history', 'retained_payment_notices', 'refund_gate'
    ] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', item);
        EXECUTE format('REVOKE ALL ON %I FROM PUBLIC, app_api, app_refunds', item);
        FOR other IN SELECT rolname FROM pg_roles WHERE rolname IN ('anon', 'authenticated', 'service_role') LOOP
            EXECUTE format('REVOKE ALL ON %I FROM %I', item, other);
        END LOOP;
    END LOOP;
    REVOKE ALL ON SEQUENCE refund_history_id_seq FROM PUBLIC, app_api, app_refunds;
    FOR other IN SELECT rolname FROM pg_roles WHERE rolname IN ('anon', 'authenticated', 'service_role') LOOP
        EXECUTE format('REVOKE ALL ON SEQUENCE refund_history_id_seq FROM %I', other);
    END LOOP;

    GRANT USAGE ON SCHEMA public, app_private TO refund_ops;
    GRANT USAGE ON SCHEMA app_private TO app_refunds;
    GRANT SELECT, INSERT ON booking_payments, refund_history TO refund_ops;
    GRANT SELECT, INSERT, UPDATE ON refund_obligations, retained_payment_notices TO refund_ops;
    -- Update is needed to lock the row for reading. The policy below still refuses every change to it.
    GRANT SELECT, UPDATE ON refund_gate TO refund_ops;
    GRANT SELECT (id, business_id, reference, status, payment_status, payment_provider, payment_id, price_minor)
        ON bookings TO refund_ops;
    GRANT UPDATE (payment_status) ON bookings TO refund_ops;
    GRANT SELECT (id, currency, payment_account_id) ON businesses TO refund_ops;

    FOREACH item IN ARRAY ARRAY['booking_payments', 'refund_obligations', 'refund_history', 'bookings'] LOOP
        EXECUTE format(
            'CREATE POLICY %I ON %I TO refund_ops USING (business_id = %s) WITH CHECK (business_id = %s)',
            item || '_refund_ops', item, tenant, tenant
        );
    END LOOP;
    EXECUTE format(
        'CREATE POLICY businesses_refund_ops ON businesses FOR SELECT TO refund_ops USING (id = %s)', tenant
    );
    -- A notice may arrive before anyone knows whose it is, so these are not kept per business.
    CREATE POLICY retained_payment_notices_refund_ops ON retained_payment_notices
        TO refund_ops USING (true) WITH CHECK (true);
    CREATE POLICY refund_gate_refund_ops ON refund_gate TO refund_ops USING (true) WITH CHECK (false);

    -- The operations. Created as refund_ops, so they run with its rights and row security applies to them.
    GRANT CREATE ON SCHEMA app_private TO refund_ops;
    SET LOCAL ROLE refund_ops;

    -- The request forms there is proof for. None yet. Changed only by a reviewed migration.
    -- resend_for is how long the same request may safely be repeated; null means it is sent once.
    CREATE FUNCTION app_private.refund_request_forms()
        RETURNS TABLE (form text, provider text, resend_for interval)
        LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp
        AS $body$ SELECT NULL::text, NULL::text, NULL::interval WHERE false $body$;

    -- What a complete list of refunds proves. The database adds up the amounts; a caller cannot state the total.
    CREATE FUNCTION app_private.refund_verdict(
        p_amount integer, p_currency text, p_payment text, p_complete boolean, p_refunds jsonb,
        OUT verdict text, OUT succeeded bigint, OUT pending bigint
    )
        LANGUAGE plpgsql IMMUTABLE SET search_path = pg_catalog, pg_temp
        AS $body$
        DECLARE
            failed bigint;
            good boolean;
        BEGIN
            verdict := 'unknown';
            succeeded := 0;
            pending := 0;
            IF p_complete IS NOT TRUE OR p_refunds IS NULL OR jsonb_typeof(p_refunds) <> 'array' THEN
                RETURN;
            END IF;
            SELECT coalesce(bool_and(coalesce(
                    r ->> 'id' <> '' AND r ->> 'payment' = p_payment AND r ->> 'currency' = p_currency
                    AND r ->> 'amount' ~ '^[1-9][0-9]{0,8}$'
                    AND r ->> 'status' IN ('succeeded', 'pending', 'failed'), false)), true)
                AND count(*) = count(DISTINCT r ->> 'id')
                INTO good FROM jsonb_array_elements(p_refunds) r;
            IF NOT good THEN
                RETURN;
            END IF;
            SELECT coalesce(sum((r ->> 'amount')::integer) FILTER (WHERE r ->> 'status' = 'succeeded'), 0),
                coalesce(sum((r ->> 'amount')::integer) FILTER (WHERE r ->> 'status' = 'pending'), 0),
                count(*) FILTER (WHERE r ->> 'status' = 'failed')
                INTO succeeded, pending, failed FROM jsonb_array_elements(p_refunds) r;
            verdict := CASE
                WHEN succeeded + pending > p_amount THEN 'conflict'
                WHEN succeeded = p_amount THEN 'settled'
                WHEN pending > 0 THEN 'pending'
                WHEN failed > 0 THEN 'failed'
                ELSE 'owed'
            END;
        END
        $body$;

    -- Reads the gate and holds it until the transaction ends, so a change to it waits for work in progress.
    CREATE FUNCTION app_private.refund_gate_state() RETURNS text
        LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        AS $body$ SELECT state FROM public.refund_gate FOR SHARE $body$;

    CREATE FUNCTION app_private.record_booking_payment(
        p_booking uuid, p_reference text, p_provider text, p_live boolean, p_account text, p_payment text,
        p_amount integer, p_currency text, p_event text
    ) RETURNS text
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        AS $body$
        DECLARE
            b record;
            held public.booking_payments;
            new_id uuid;
        BEGIN
            IF p_provider IS NULL OR p_live IS NULL OR p_account IS NULL OR p_payment IS NULL OR p_amount IS NULL
                OR p_currency IS NULL OR p_event IS NULL THEN
                RETURN 'incomplete';
            END IF;
            SELECT k.id, k.business_id, k.reference, k.price_minor, z.currency, z.payment_account_id INTO b
                FROM public.bookings k JOIN public.businesses z ON z.id = k.business_id
                WHERE k.id = p_booking FOR UPDATE OF k;
            IF NOT FOUND THEN
                RETURN 'not_found';
            END IF;
            SELECT * INTO held FROM public.booking_payments WHERE booking_id = p_booking;
            IF FOUND THEN
                RETURN CASE
                    WHEN (held.provider, held.live, held.account_id, held.payment_id, held.amount_minor, held.currency)
                        = (p_provider, p_live, p_account, p_payment, p_amount, p_currency) THEN 'already'
                    ELSE 'conflict'
                END;
            END IF;
            IF b.reference IS DISTINCT FROM p_reference OR b.payment_account_id IS DISTINCT FROM p_account
                OR b.price_minor <> p_amount OR b.currency <> p_currency THEN
                RETURN 'mismatch';
            END IF;
            BEGIN
                INSERT INTO public.booking_payments (business_id, booking_id, provider, live, account_id, payment_id,
                    amount_minor, currency, source, source_id)
                VALUES (b.business_id, b.id, p_provider, p_live, p_account, p_payment, p_amount, p_currency,
                    'payment_notice', p_event) RETURNING id INTO new_id;
            EXCEPTION WHEN unique_violation THEN
                RETURN 'conflict'; -- held elsewhere, perhaps by another business; which one is never said
            END;
            INSERT INTO public.refund_history (business_id, payment_row_id, kind, detail)
                VALUES (b.business_id, new_id, 'payment_recorded', jsonb_build_object('event', p_event));
            RETURN 'recorded';
        END
        $body$;

    -- Records the debt. Called in the same transaction that cancels the booking or marks a late payment.
    CREATE FUNCTION app_private.admit_refund(p_booking uuid, p_reason text) RETURNS text
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        AS $body$
        DECLARE
            b record;
            paid public.booking_payments;
            made uuid;
        BEGIN
            IF app_private.refund_gate_state() <> 'ledger' THEN
                RAISE EXCEPTION 'the refund ledger is not open' USING ERRCODE = '55000';
            END IF;
            IF p_reason IS NULL OR p_reason NOT IN ('customer_cancelled', 'business_cancelled', 'late_payment') THEN
                RAISE EXCEPTION 'not a reason a caller may give' USING ERRCODE = '22023';
            END IF;
            SELECT id, status, payment_status, payment_provider, payment_id INTO b FROM public.bookings
                WHERE id = p_booking FOR UPDATE;
            IF NOT FOUND THEN
                RETURN 'not_found';
            END IF;
            IF b.payment_status NOT IN ('paid', 'refunded')
                OR b.status <> (CASE p_reason WHEN 'late_payment' THEN 'expired' ELSE 'cancelled' END) THEN
                RETURN 'not_owed';
            END IF;
            SELECT * INTO paid FROM public.booking_payments
                WHERE booking_id = p_booking AND provider = b.payment_provider AND payment_id = b.payment_id;
            IF NOT FOUND THEN
                RETURN 'no_payment_proof';
            END IF;
            INSERT INTO public.refund_obligations (business_id, payment_row_id, amount_minor, reason)
                VALUES (paid.business_id, paid.id, paid.amount_minor, p_reason)
                ON CONFLICT (payment_row_id) DO NOTHING RETURNING id INTO made;
            IF made IS NULL THEN
                RETURN 'already';
            END IF;
            INSERT INTO public.refund_history (business_id, payment_row_id, obligation_id, kind, detail)
                VALUES (paid.business_id, paid.id, made, 'admitted', jsonb_build_object('reason', p_reason));
            RETURN 'admitted';
        END
        $body$;

    -- What the screens may show about one booking's refund.
    CREATE FUNCTION app_private.refund_progress(p_booking uuid)
        RETURNS TABLE (state text, accountable text, amount_minor integer, refunded_minor bigint, pending_minor bigint,
            currency text, unresolved boolean, checked_at timestamptz)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        AS $body$
            SELECT o.state, o.accountable, o.amount_minor, o.refunded_minor, o.pending_minor, p.currency,
                o.request_outcome IS NOT DISTINCT FROM 'unresolved', o.verified_at
            FROM public.refund_obligations o JOIN public.booking_payments p ON p.id = o.payment_row_id
            WHERE p.booking_id = p_booking
                AND o.business_id = NULLIF(current_setting('app.business_id', true), '')::uuid
        $body$;

    -- Takes the named business's next due obligation for two minutes. Only the holder of the token may act on it.
    -- The caller commits the claim before it does anything else. Kept open, the claim would hold the obligation while
    -- reconcile_refund waits for the booking, and a notice for the same payment could deadlock with it.
    CREATE FUNCTION app_private.claim_refund()
        RETURNS TABLE (obligation uuid, token uuid, claimed_until timestamptz, state text, accountable text,
            checks integer, closed_at timestamptz, provider text, live boolean, account_id text, payment_id text,
            reference text, amount_minor integer, currency text, request_id uuid, request_minor integer)
        LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        AS $body$
            WITH due AS (
                SELECT o.id FROM public.refund_obligations o
                WHERE o.next_check_at <= clock_timestamp()
                    AND (o.claimed_until IS NULL OR o.claimed_until <= clock_timestamp())
                ORDER BY o.next_check_at LIMIT 1 FOR UPDATE SKIP LOCKED
            ), taken AS (
                UPDATE public.refund_obligations o SET claim_token = gen_random_uuid(), checks = o.checks + 1,
                    claimed_until = clock_timestamp() + interval '2 minutes'
                FROM due WHERE o.id = due.id RETURNING o.*
            )
            SELECT t.id, t.claim_token, t.claimed_until, t.state, t.accountable, t.checks, t.closed_at, p.provider,
                p.live, p.account_id, p.payment_id, b.reference, p.amount_minor, p.currency, t.request_id,
                t.request_minor
            FROM taken t JOIN public.booking_payments p ON p.id = t.payment_row_id
                JOIN public.bookings b ON b.id = p.booking_id
        $body$;

    -- Decides whether a request may be sent, and saves its identity before it is. One request per obligation, ever.
    CREATE FUNCTION app_private.begin_refund_request(
        p_obligation uuid, p_token uuid, p_complete boolean, p_refunds jsonb, p_form text,
        OUT decision text, OUT request uuid, OUT amount integer, OUT send_by timestamptz
    )
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        AS $body$
        DECLARE
            o public.refund_obligations;
            p public.booking_payments;
            v record;
            f record;
        BEGIN
            IF app_private.refund_gate_state() <> 'ledger' THEN
                decision := 'gate_closed';
                RETURN;
            END IF;
            SELECT * INTO o FROM public.refund_obligations WHERE id = p_obligation FOR UPDATE;
            IF NOT FOUND OR p_token IS NULL OR o.claim_token IS DISTINCT FROM p_token
                OR o.claimed_until <= clock_timestamp() THEN
                decision := 'claim_lost';
                RETURN;
            END IF;
            IF o.state <> 'active' OR o.accountable <> 'worker' THEN
                decision := 'not_allowed';
                RETURN;
            END IF;
            SELECT * INTO p FROM public.booking_payments WHERE id = o.payment_row_id;
            SELECT * INTO v
                FROM app_private.refund_verdict(p.amount_minor, p.currency, p.payment_id, p_complete, p_refunds);
            IF v.verdict <> 'owed' THEN
                decision := 'not_owed_now';
                RETURN;
            END IF;
            SELECT * INTO f FROM app_private.refund_request_forms() k WHERE k.form = p_form AND k.provider = p.provider;
            IF NOT FOUND THEN
                decision := 'not_supported';
                RETURN;
            END IF;
            IF o.request_id IS NULL THEN
                UPDATE public.refund_obligations SET request_id = gen_random_uuid(), requested_at = clock_timestamp(),
                    request_form = p_form, resend_until = clock_timestamp() + f.resend_for,
                    request_outcome = 'unresolved', request_minor = p.amount_minor - v.succeeded
                    WHERE id = o.id RETURNING * INTO o;
                decision := 'send';
            ELSIF o.request_outcome = 'unresolved' AND o.request_form = p_form AND o.resend_until > clock_timestamp()
                AND o.request_minor = p.amount_minor - v.succeeded THEN
                decision := 'repeat';
            ELSE
                decision := 'window_over';
                RETURN;
            END IF;
            request := o.request_id;
            amount := o.request_minor;
            send_by := least(o.claimed_until, clock_timestamp() + interval '30 seconds',
                CASE decision WHEN 'repeat' THEN o.resend_until END);
            INSERT INTO public.refund_history (business_id, payment_row_id, obligation_id, kind, detail)
                VALUES (o.business_id, p.id, o.id,
                    CASE decision WHEN 'send' THEN 'request_recorded' ELSE 'request_repeated' END,
                    jsonb_build_object('request', request, 'amount', amount, 'claim', p_token, 'send_by', send_by,
                        'form', p_form, 'refunds', p_refunds));
        END
        $body$;

    -- Records what the provider's list shows, and is the only thing that closes or reopens a debt. The caller says
    -- when to look next; the database keeps that between one minute and one day while the debt is open, and between
    -- one minute and 90 days once it is closed. Null means the longest wait while open, and no further look once it
    -- is closed.
    CREATE FUNCTION app_private.reconcile_refund(
        p_obligation uuid, p_token uuid, p_complete boolean, p_refunds jsonb, p_next_check timestamptz,
        p_code text DEFAULT NULL, p_refused boolean DEFAULT false
    ) RETURNS text
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        AS $body$
        DECLARE
            moment constant timestamptz := clock_timestamp();
            o public.refund_obligations;
            p public.booking_payments;
            v record;
            who text;
            new_state text;
            outcome text;
            due timestamptz;
            shown integer;
        BEGIN
            -- Take the booking first, as admission and notices do, so that no two of them wait for each other.
            -- This holds only if the claim was committed first; see claim_refund.
            PERFORM 1 FROM public.bookings WHERE id = (
                SELECT k.booking_id FROM public.refund_obligations d
                    JOIN public.booking_payments k ON k.id = d.payment_row_id WHERE d.id = p_obligation
            ) FOR UPDATE;
            SELECT * INTO o FROM public.refund_obligations WHERE id = p_obligation FOR UPDATE;
            IF NOT FOUND OR p_token IS NULL OR o.claim_token IS DISTINCT FROM p_token
                OR o.claimed_until <= clock_timestamp() THEN
                RETURN 'claim_lost';
            END IF;
            SELECT * INTO p FROM public.booking_payments WHERE id = o.payment_row_id;
            SELECT * INTO v
                FROM app_private.refund_verdict(p.amount_minor, p.currency, p.payment_id, p_complete, p_refunds);
            new_state := CASE v.verdict WHEN 'unknown' THEN o.state WHEN 'settled' THEN 'closed' ELSE 'active' END;
            who := o.accountable;
            IF new_state = 'active' THEN
                due := least(greatest(coalesce(p_next_check, 'infinity'), moment + interval '1 minute'),
                    moment + interval '1 day');
            ELSIF p_next_check IS NOT NULL THEN
                due := least(greatest(p_next_check, moment + interval '1 minute'), moment + interval '90 days');
            END IF;
            IF v.verdict = 'unknown' THEN
                IF o.verdict IS DISTINCT FROM 'unknown' THEN
                    INSERT INTO public.refund_history (business_id, payment_row_id, obligation_id, kind, detail)
                        VALUES (o.business_id, p.id, o.id, 'observed',
                            jsonb_build_object('verdict', 'unknown', 'code', p_code));
                END IF;
                UPDATE public.refund_obligations SET verdict = 'unknown', next_check_at = due, claim_token = NULL,
                    claimed_until = NULL WHERE id = o.id;
                RETURN 'unknown';
            END IF;
            -- Our request is seen only when the provider lists a refund that carries its identity.
            outcome := CASE
                WHEN o.request_id IS NULL THEN o.request_outcome
                WHEN EXISTS (
                    SELECT 1 FROM jsonb_array_elements(p_refunds) r WHERE r ->> 'request' = o.request_id::text
                ) THEN 'seen'
                WHEN p_refused AND o.request_outcome = 'unresolved' THEN 'refused'
                ELSE o.request_outcome
            END;
            IF new_state = 'active' THEN
                IF v.verdict = 'conflict' THEN
                    who := 'platform_operator';
                ELSIF o.state = 'closed' OR v.verdict = 'failed' OR (v.verdict = 'owed' AND p_refused) THEN
                    who := 'business_owner';
                ELSIF v.verdict = 'owed' AND o.accountable = 'worker' AND o.request_id IS NOT NULL
                    AND (coalesce(o.resend_until, moment) <= moment
                        OR o.request_minor <> p.amount_minor - v.succeeded) THEN
                    who := 'platform_operator';
                END IF;
                -- While our own request is unresolved, nobody may be told to repay another way.
                IF outcome = 'unresolved' AND who = 'business_owner' THEN
                    who := 'platform_operator';
                END IF;
            END IF;
            IF (o.verdict, o.refunded_minor, o.pending_minor) IS DISTINCT FROM (v.verdict, v.succeeded, v.pending)
                OR new_state <> o.state OR outcome IS DISTINCT FROM o.request_outcome THEN
                INSERT INTO public.refund_history (business_id, payment_row_id, obligation_id, kind, detail)
                    VALUES (o.business_id, p.id, o.id, 'observed',
                        jsonb_build_object('verdict', v.verdict, 'succeeded', v.succeeded, 'pending', v.pending,
                            'owed', p.amount_minor, 'refunds', p_refunds, 'code', p_code, 'claim', p_token,
                            'request', outcome));
            END IF;
            IF new_state <> o.state THEN
                INSERT INTO public.refund_history (business_id, payment_row_id, obligation_id, kind)
                    VALUES (o.business_id, p.id, o.id, CASE new_state WHEN 'closed' THEN 'closed' ELSE 'reopened' END);
            END IF;
            UPDATE public.bookings SET payment_status = CASE new_state WHEN 'closed' THEN 'refunded' ELSE 'paid' END
                WHERE id = p.booking_id;
            GET DIAGNOSTICS shown = ROW_COUNT;
            IF shown <> 1 THEN
                RAISE EXCEPTION 'the booking was not found';
            END IF;
            IF who <> o.accountable THEN
                INSERT INTO public.refund_history (business_id, payment_row_id, obligation_id, kind, detail)
                    VALUES (o.business_id, p.id, o.id, 'handed_over',
                        jsonb_build_object('from', o.accountable, 'to', who, 'code', p_code));
            END IF;
            UPDATE public.refund_obligations SET state = new_state, accountable = who, request_outcome = outcome,
                verdict = v.verdict, refunded_minor = v.succeeded, pending_minor = v.pending, verified_at = moment,
                next_check_at = due, claim_token = NULL, claimed_until = NULL,
                closed_at = CASE new_state WHEN 'closed' THEN coalesce(o.closed_at, moment) END
                WHERE id = o.id;
            RETURN v.verdict;
        END
        $body$;

    -- Keeps a notice that cannot be applied now. It needs no business: often that is what is not known.
    CREATE FUNCTION app_private.retain_payment_notice(
        p_provider text, p_live boolean, p_account text, p_event text, p_kind text, p_reason text, p_reference text,
        p_checkout text, p_payment text, p_amount integer, p_currency text
    ) RETURNS text
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        AS $body$
        DECLARE
            made uuid;
        BEGIN
            INSERT INTO public.retained_payment_notices (provider, live, account_id, event_id, kind, reason, reference,
                checkout_id, payment_id, amount_minor, currency, accountable)
            VALUES (p_provider, p_live, p_account, p_event, p_kind, p_reason, p_reference, p_checkout, p_payment,
                p_amount, p_currency, CASE p_kind WHEN 'refund' THEN 'worker' ELSE 'platform_operator' END)
            ON CONFLICT DO NOTHING RETURNING id INTO made;
            RETURN CASE WHEN made IS NULL THEN 'already' ELSE 'retained' END;
        END
        $body$;

    -- Takes the next due refund notice, of any business: whose it is gets looked up afterwards.
    CREATE FUNCTION app_private.claim_payment_notice() RETURNS SETOF public.retained_payment_notices
        LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        AS $body$
            UPDATE public.retained_payment_notices n SET claim_token = gen_random_uuid(),
                claimed_until = clock_timestamp() + interval '2 minutes'
            WHERE n.id = (
                SELECT id FROM public.retained_payment_notices
                WHERE kind = 'refund' AND next_check_at <= clock_timestamp()
                    AND (claimed_until IS NULL OR claimed_until <= clock_timestamp())
                ORDER BY next_check_at LIMIT 1 FOR UPDATE SKIP LOCKED
            )
            RETURNING n.*
        $body$;

    -- Applies a refund notice by what the provider's list shows, never by what the notice says. With an obligation,
    -- the obligation is checked now, or once the check in progress has ended. Without one, the refunds are saved as
    -- evidence, which creates no debt.
    CREATE FUNCTION app_private.apply_refund_notice(p_notice uuid, p_token uuid, p_complete boolean, p_refunds jsonb)
        RETURNS text
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        AS $body$
        DECLARE
            n public.retained_payment_notices;
            p public.booking_payments;
            holder uuid;
            busy_until timestamptz;
            owed uuid;
            v record;
            b record;
            result text;
            shown text;
        BEGIN
            -- Applying a notice can record a debt and change a booking, so not while the old refund path decides.
            IF app_private.refund_gate_state() = 'legacy' THEN
                RAISE EXCEPTION 'the refund ledger is not open' USING ERRCODE = '55000';
            END IF;
            SELECT * INTO n FROM public.retained_payment_notices WHERE id = p_notice FOR UPDATE;
            IF NOT FOUND OR p_token IS NULL OR n.claim_token IS DISTINCT FROM p_token
                OR n.claimed_until <= clock_timestamp() THEN
                RETURN 'claim_lost';
            END IF;
            holder := app_private.business_id_for_recorded_payment(n.provider, n.live, n.account_id, n.payment_id);
            IF holder IS NULL THEN
                UPDATE public.retained_payment_notices SET state = 'waiting', reason = 'no_recorded_payment',
                    claim_token = NULL, claimed_until = NULL, next_check_at = clock_timestamp() + interval '1 hour',
                    accountable = CASE
                        WHEN received_at < now() - interval '24 hours' THEN 'platform_operator' ELSE accountable
                    END
                    WHERE id = n.id;
                RETURN 'waiting';
            END IF;
            -- The payment is known, but its business is not the one named, or none is. Nothing is changed.
            IF holder IS DISTINCT FROM NULLIF(current_setting('app.business_id', true), '')::uuid THEN
                RETURN 'wrong_business';
            END IF;
            SELECT * INTO STRICT p FROM public.booking_payments
                WHERE (provider, live, account_id, payment_id) = (n.provider, n.live, n.account_id, n.payment_id);
            -- Take the booking first, as admission does, so the two cannot miss each other.
            SELECT status, payment_status INTO STRICT b FROM public.bookings WHERE id = p.booking_id FOR UPDATE;
            SELECT claimed_until INTO busy_until FROM public.refund_obligations
                WHERE payment_row_id = p.id FOR UPDATE;
            IF busy_until > clock_timestamp() THEN
                -- The check in progress may hold a list read before this notice. Keep the notice until it has ended.
                UPDATE public.retained_payment_notices SET state = 'active', business_id = p.business_id,
                    claim_token = NULL, claimed_until = NULL, next_check_at = busy_until,
                    reason = 'refund_being_checked' WHERE id = n.id;
                RETURN 'still_open';
            END IF;
            UPDATE public.refund_obligations SET next_check_at = clock_timestamp()
                WHERE payment_row_id = p.id RETURNING id INTO owed;
            IF owed IS NULL AND b.status IN ('cancelled', 'expired') THEN
                -- Cancelled before the ledger opened. The appointment is off, so the debt is real; a person holds it.
                INSERT INTO public.refund_obligations (business_id, payment_row_id, amount_minor, reason, accountable)
                    VALUES (p.business_id, p.id, p.amount_minor, 'found_by_check', 'business_owner')
                    RETURNING id INTO owed;
                INSERT INTO public.refund_history (business_id, payment_row_id, obligation_id, kind, detail)
                    VALUES (p.business_id, p.id, owed, 'admitted',
                        jsonb_build_object('reason', 'found_by_check', 'notice', n.id));
            END IF;
            IF owed IS NOT NULL THEN
                result := 'obligation_checked_now';
            ELSE
                -- Another notice of this payment saved what it saw after this one was claimed (for two minutes, see
                -- claim_payment_notice). This list may be the older one, so the provider is looked at again.
                IF EXISTS (
                    SELECT 1 FROM public.refund_history WHERE payment_row_id = p.id AND kind = 'observed'
                        AND at >= n.claimed_until - interval '2 minutes'
                ) THEN
                    UPDATE public.retained_payment_notices SET state = 'active', business_id = p.business_id,
                        claim_token = NULL, claimed_until = NULL, next_check_at = clock_timestamp(),
                        reason = 'refund_seen_since' WHERE id = n.id;
                    RETURN 'still_open';
                END IF;
                SELECT * INTO v
                    FROM app_private.refund_verdict(p.amount_minor, p.currency, p.payment_id, p_complete, p_refunds);
                IF v.verdict <> 'unknown' THEN
                    INSERT INTO public.refund_history (business_id, payment_row_id, kind, detail)
                        VALUES (p.business_id, p.id, 'observed',
                            jsonb_build_object('verdict', v.verdict, 'succeeded', v.succeeded, 'pending', v.pending,
                                'refunds', p_refunds, 'notice', n.id));
                    shown := CASE v.verdict WHEN 'settled' THEN 'refunded' ELSE 'paid' END;
                    IF b.payment_status IS DISTINCT FROM shown THEN
                        UPDATE public.bookings SET payment_status = shown WHERE id = p.booking_id;
                    END IF;
                END IF;
                IF v.verdict NOT IN ('settled', 'owed') THEN
                    UPDATE public.retained_payment_notices SET state = 'active', business_id = p.business_id,
                        claim_token = NULL, claimed_until = NULL, next_check_at = clock_timestamp() + interval '1 hour',
                        reason = 'refund_' || v.verdict,
                        accountable = CASE v.verdict
                            WHEN 'failed' THEN 'business_owner' WHEN 'conflict' THEN 'platform_operator'
                            ELSE accountable
                        END
                        WHERE id = n.id;
                    RETURN 'still_open';
                END IF;
                result := 'evidence_recorded';
            END IF;
            UPDATE public.retained_payment_notices SET state = 'closed', outcome = result,
                closed_at = clock_timestamp(), business_id = p.business_id, next_check_at = NULL, claim_token = NULL,
                claimed_until = NULL WHERE id = n.id;
            RETURN result;
        END
        $body$;

    -- Runs at commit. A paid booking needs its payment record, for the price it shows; a paid booking that is off needs
    -- its obligation.
    CREATE FUNCTION app_private.check_paid_booking() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        AS $body$
        DECLARE
            b record;
            paid uuid;
            amount integer;
        BEGIN
            SELECT id, status, payment_status, payment_provider, payment_id, price_minor INTO b
                FROM public.bookings WHERE id = NEW.id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'name the business before changing a payment' USING ERRCODE = '23514';
            END IF;
            IF b.payment_status NOT IN ('paid', 'refunded') THEN
                RETURN NULL;
            END IF;
            SELECT id, amount_minor INTO paid, amount FROM public.booking_payments
                WHERE booking_id = b.id AND provider = b.payment_provider AND payment_id = b.payment_id;
            IF paid IS NULL AND b.payment_status = 'refunded' THEN
                RETURN NULL; -- refunded before the ledger opened
            END IF;
            IF paid IS NULL THEN
                RAISE EXCEPTION 'a paid booking needs its payment record' USING ERRCODE = '23514';
            END IF;
            IF amount <> b.price_minor THEN
                RAISE EXCEPTION 'the price of a paid booking is what was paid' USING ERRCODE = '23514';
            END IF;
            IF b.status IN ('cancelled', 'expired')
                AND NOT EXISTS (SELECT 1 FROM public.refund_obligations WHERE payment_row_id = paid) THEN
                RAISE EXCEPTION 'a paid booking cannot be off without a refund obligation' USING ERRCODE = '23514';
            END IF;
            RETURN NULL;
        END
        $body$;

    RESET ROLE;
    REVOKE CREATE ON SCHEMA app_private FROM refund_ops;

    -- Two lookups across businesses, for the worker. Like those of 0038 they return identifiers only.
    CREATE FUNCTION app_private.businesses_with_due_refunds(p_limit integer) RETURNS SETOF uuid
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        AS $body$
            SELECT business_id FROM public.refund_obligations
            WHERE next_check_at <= now() AND (claimed_until IS NULL OR claimed_until <= now())
            GROUP BY business_id ORDER BY min(next_check_at) LIMIT least(greatest(p_limit, 0), 500)
        $body$;

    CREATE FUNCTION app_private.business_id_for_recorded_payment(
        p_provider text, p_live boolean, p_account text, p_payment text
    ) RETURNS uuid
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        AS $body$
            SELECT business_id FROM public.booking_payments
            WHERE (provider, live, account_id, payment_id) = (p_provider, p_live, p_account, p_payment)
        $body$;

    -- Runs with the caller's own rights, so it sees who is really asking.
    CREATE FUNCTION app_private.guard_booking_payment() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
        AS $body$
        BEGIN
            IF current_user = 'refund_ops' THEN
                RETURN NEW;
            END IF;
            IF TG_OP = 'INSERT' THEN
                IF NEW.payment_status IN ('paid', 'refunded') OR NEW.payment_id IS NOT NULL THEN
                    RAISE EXCEPTION 'a booking is not created paid' USING ERRCODE = '42501';
                END IF;
                RETURN NEW;
            END IF;
            IF NEW.payment_status IS DISTINCT FROM OLD.payment_status
                AND (NEW.payment_status = 'refunded' OR OLD.payment_status IN ('paid', 'refunded')) THEN
                RAISE EXCEPTION 'only the refund operations change a settled payment' USING ERRCODE = '42501';
            END IF;
            IF OLD.payment_id IS NOT NULL AND (NEW.payment_id, NEW.payment_provider, NEW.price_minor)
                IS DISTINCT FROM (OLD.payment_id, OLD.payment_provider, OLD.price_minor) THEN
                RAISE EXCEPTION 'a recorded payment does not change' USING ERRCODE = '42501';
            END IF;
            RETURN NEW;
        END
        $body$;

    -- Both triggers are switched off here and stay off until the refund path moves to the ledger.
    CREATE TRIGGER bookings_payment_guard BEFORE INSERT OR UPDATE ON bookings
        FOR EACH ROW EXECUTE FUNCTION app_private.guard_booking_payment();
    CREATE CONSTRAINT TRIGGER bookings_payment_check
        AFTER INSERT OR UPDATE OF status, payment_status, payment_id, payment_provider ON bookings
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.payment_status IN ('paid', 'refunded'))
        EXECUTE FUNCTION app_private.check_paid_booking();
    ALTER TABLE bookings DISABLE TRIGGER bookings_payment_guard;
    ALTER TABLE bookings DISABLE TRIGGER bookings_payment_check;

    -- Who may run what. PostgreSQL, or a default privilege of the hosting provider, may let other roles run a new
    -- function, so that is taken away by name first. Each owner takes away and grants its own.
    FOR f IN
        SELECT p.oid FROM pg_proc p WHERE p.pronamespace = 'app_private'::regnamespace AND p.proname IN (
            'businesses_with_due_refunds', 'business_id_for_recorded_payment', 'guard_booking_payment')
    LOOP
        EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC', f);
        FOR other IN SELECT rolname FROM pg_roles WHERE rolname IN ('anon', 'authenticated', 'service_role') LOOP
            EXECUTE format('REVOKE ALL ON FUNCTION %s FROM %I', f, other);
        END LOOP;
    END LOOP;
    GRANT EXECUTE ON FUNCTION app_private.businesses_with_due_refunds(integer) TO app_refunds;
    GRANT EXECUTE ON FUNCTION app_private.business_id_for_recorded_payment(text, boolean, text, text)
        TO app_refunds, refund_ops;

    SET LOCAL ROLE refund_ops;
    FOR f IN
        SELECT p.oid FROM pg_proc p
        WHERE p.pronamespace = 'app_private'::regnamespace AND p.proowner = 'refund_ops'::regrole
    LOOP
        EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC', f);
        FOR other IN SELECT rolname FROM pg_roles WHERE rolname IN ('anon', 'authenticated', 'service_role') LOOP
            EXECUTE format('REVOKE ALL ON FUNCTION %s FROM %I', f, other);
        END LOOP;
    END LOOP;
    GRANT EXECUTE ON FUNCTION
        app_private.refund_gate_state(),
        app_private.record_booking_payment(uuid, text, text, boolean, text, text, integer, text, text),
        app_private.admit_refund(uuid, text),
        app_private.refund_progress(uuid),
        app_private.retain_payment_notice(
            text, boolean, text, text, text, text, text, text, text, integer, text
        ) TO app_api;
    GRANT EXECUTE ON FUNCTION
        app_private.claim_refund(),
        app_private.begin_refund_request(uuid, uuid, boolean, jsonb, text),
        app_private.reconcile_refund(uuid, uuid, boolean, jsonb, timestamptz, text, boolean),
        app_private.claim_payment_notice(),
        app_private.apply_refund_notice(uuid, uuid, boolean, jsonb) TO app_refunds;
    RESET ROLE;

    -- Nobody can switch to refund_ops any more. Its creator keeps only the right to grant it to a later migration.
    REVOKE refund_ops FROM CURRENT_USER;

    INSERT INTO schema_migrations (version) VALUES ('0041_refund_storage');
END
$migration$;
