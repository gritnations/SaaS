# Database authority

What each database role may do, and why. This is the one register of database access: a role, grant or bypass is
recorded here and nowhere else, and other sections and documents point here.

Three kinds of fact are kept apart:

- **The repository contract.** What `migrations/` builds. CI and local test databases hold exactly this, and
  `tests/test_app_api_role_postgres.py` checks `app_api` against it on a real PostgreSQL database;
  `tests/test_refund_storage_postgres.py` checks `refund_ops` and `app_refunds`. Everything in "The
  register" below is the repository contract.
- **The deployed state.** What a hosted database actually holds. It is not recorded here: see "Deployed state".
- **Proposed.** In no database and in no merged migration. Listed under "Proposed changes".

## The register

### Every role, as the migrations build it

| Role                    | Who uses it                                                                            | Read                                                             | Write                                                              | Execute                                                                                                            | Inherited access and switching                                                                                                                                                                                                        | Row security                            |
| ----------------------- | -------------------------------------------------------------------------------------- | ---------------------------------------------------------------- | ------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------- |
| The database owner      | `scripts/migrate.py`, and people administering the database                            | every table                                                      | every table; changes the schema                                    | every function it owns                                                                                             | owns every object the migrations create, except the refund operations, which `refund_ops` owns (0041); may switch to `app_api` but does not inherit it (0014); may grant `refund_ops` and `app_refunds` but not switch to them (0041) | bypasses, as the owner                  |
| `app_api`               | the API, through `DATABASE_URL`                                                        | the tables below                                                 | the tables below                                                   | five lookups (0039, 0040), five refund operations (0041) and `claim_google_account` (0042), listed below; may use the schema `app_private` (0038) | member of no role; does not inherit (0037)                                                                                                                                                                                            | bypasses, until the last part of step 2 |
| `refund_ops`            | nobody signs in as it; it owns the refund operations (0041), which run with its rights | the refund tables; listed columns of `bookings` and `businesses` | the refund tables, except the gate; `payment_status` on `bookings` | what it owns; `business_id_for_recorded_payment`                                                                   | member of no role; does not inherit; nobody can switch to it                                                                                                                                                                          | applies; policies below                 |
| `app_refunds`           | a later refund worker; no password is set and nothing uses it yet (0041)               | no table                                                         | no table                                                           | the seven refund functions listed below; may use the schema `app_private`                                          | member of no role; does not inherit                                                                                                                                                                                                   | applies; no policies, so no rows        |
| `PUBLIC`                | every role                                                                             | no table                                                         | no table                                                           | no function in `app_private` (0038, 0040, 0041)                                                                    | none                                                                                                                                                                                                                                  | not applicable                          |
| `anon`, `authenticated` | the hosting provider's Data API; this platform does not call it                        | no table                                                         | no table                                                           | no function in `app_private`                                                                                       | none                                                                                                                                                                                                                                  | applies; no policies, so no rows        |

Every migration that adds a table revokes all rights on it from `anon` and `authenticated`. Every table has row
security turned on. The only policies are those for `refund_ops` (0041); `app_api` has none yet.

The hosting provider creates further roles of its own, including `service_role` and `authenticator`. The migrations
grant them nothing. Where `service_role` exists they revoke two things: the right to run `staff_email_in_use` (0040),
and every right on the refund tables, their one sequence and the refund functions (0041).
Otherwise the repository contract says nothing about these roles. What they hold on a hosted database is part of the
deployed state.

Ownership and migration are not yet separate roles.

`app_api` can log in. It is not a superuser, cannot create roles or databases, does not replicate, does not inherit,
is a member of no role, owns nothing and cannot create objects in the public schema. It bypasses row-level security:
there are no row policies for it yet, so which business a request may reach is decided in the application code.

### What `app_api` may run

| Lookup                       | Granted in |
| ---------------------------- | ---------- |
| `business_id_for_member`     | 0039       |
| `business_ids_for_user`      | 0039       |
| `business_id_for_invitation` | 0039       |
| `business_id_for_slug`       | 0039       |
| `staff_email_in_use`         | 0040       |

It may also run five refund operations (0041). Nothing calls them yet; the live refund path does not use them.

| Operation                | What it does                                                                        |
| ------------------------ | ----------------------------------------------------------------------------------- |
| `refund_gate_state`      | reads the gate, and holds it until the transaction ends                             |
| `record_booking_payment` | records a proven payment of a booking, if it matches the booking                    |
| `admit_refund`           | records that a cancelled or late-paid booking is owed a refund; refused at `legacy` |
| `refund_progress`        | shows one booking's refund, for the named business only                             |
| `retain_payment_notice`  | keeps a payment notice that cannot be applied; no business is named                 |

It may also run `claim_google_account` (0042), which atomically claims a Google account by its verified `sub`
identifier for the current transaction's `app.business_id` and enforces the durable revocation boundary against
overlapping sign-ins without exposing other businesses' rows.

These grants are in the code. Like every grant here, each counts as deployed only once it has been checked on that
database; see "Deployed state". No other function in `app_private` is granted to `app_api`.

### What `app_api` may do on each table

| Table                | Privileges                                           | Why                                                   |
| -------------------- | ---------------------------------------------------- | ----------------------------------------------------- |
| `businesses`         | select, insert; update on listed columns (0037)      | Sign-up creates one; settings, plans and payments     |
| `business_members`   | select, insert, delete; update on the staff switches | Sign-up, joining and removing staff                   |
| `team_invitations`   | select, insert, update                               | Inviting staff                                        |
| `services`           | select, insert, update                               | The owner's services                                  |
| `weekly_hours`       | select, insert, delete                               | Opening hours are replaced as a set                   |
| `time_off`           | select, insert, delete                               | Days off                                              |
| `bookings`           | select, insert, update                               | Bookings are cancelled or moved, never deleted        |
| `booking_looks`      | select, insert, update, delete                       | The booking page design                               |
| `business_logos`     | select, insert, delete                               | The logo                                              |
| `email_log`          | insert                                               | A record that can be added to and not read or changed |
| `payment_events`     | insert                                               | Each payment notice is recorded once                  |
| `trial_notices`      | select, insert, update                               | Trial emails                                          |
| `reminder_tests`     | select, insert                                       | Limit on test reminders                               |
| `email_caps`         | select, update                                       | Monthly email limits per plan                         |
| `email_usage`        | select, insert, update                               | Emails counted against the limit                      |
| `google_connections`    | select, insert, update, delete                       | A business's Google connection                        |
| `google_sign_ins`       | select, insert, delete                               | A sign-in under way                                   |
| `google_account_claims` | select, insert, update, delete                       | Active Google account claims and pending revocations  |
| the refund tables    | none                                                 | Reached only through the operations above (0041)      |
| `schema_migrations`  | none                                                 | The migration record                                  |

The `businesses` columns it may update are listed in `migrations/0037_app_api_authority.sql`. The identifier, `slug`,
`time_zone` and `currency` are not among them. Before 0037 is applied, `app_api` may update every column of
`businesses` and still inherits roles it is granted.

### The refund roles (0041)

`refund_ops` owns the refund operations. Each runs with its rights whoever calls it, so row security applies to it even
while `app_api` still skips row security. It reads `app.business_id` and never sets it: the caller names the business,
after its own check of the right to act for it.

| Table                      | `refund_ops` may                                                                                             | Which rows                                         |
| -------------------------- | ------------------------------------------------------------------------------------------------------------ | -------------------------------------------------- |
| `booking_payments`         | select, insert                                                                                               | the named business's                               |
| `refund_obligations`       | select, insert, update                                                                                       | the named business's                               |
| `refund_history`           | select, insert                                                                                               | the named business's                               |
| `retained_payment_notices` | select, insert, update                                                                                       | all: a notice may arrive with its business unknown |
| `refund_gate`              | select; update only so that it can lock the row, and the policy refuses every change                         | its one row                                        |
| `bookings`                 | select on the identifier, business, reference, status, price and payment columns; update on `payment_status` | the named business's                               |
| `businesses`               | select on `id`, `currency` and `payment_account_id`                                                          | the named business's                               |

`app_refunds` may run seven functions and nothing else: `claim_refund`, `begin_refund_request`, `reconcile_refund`,
`claim_payment_notice`, `apply_refund_notice`, `businesses_with_due_refunds` and `business_id_for_recorded_payment`.
`claim_payment_notice` hands out the next due notice of any business, because whose it is gets looked up afterwards.
The last two are lookups across businesses that return identifiers only and run with the database owner's rights.

`refund_verdict`, `refund_request_forms`, `check_paid_booking` and `guard_booking_payment` are granted to no login.
`refund_request_forms` lists the provider requests that are proven safe to send. It is empty, so none can be prepared.

The two triggers on `bookings` are created switched off and the gate says `legacy`. Switching them on, opening the gate
and giving `app_refunds` a password are separate steps, each needing its own decision.

### Standing limits

These hold for every future grant. The tests in `tests/test_business_lookups_postgres.py` fail if either lookup is
granted to `app_api`.

- `app_api`, the web login, may **never** run `all_business_ids`. Only a separate login for the scheduled jobs may.
- Whether `app_api` may run `google_account_in_use` is **undecided**. It is not granted until a caller and a written
  reason are agreed; see "The Google account rule".

### Proposed changes

None of these is in a migration yet.

| Change                                                                                                | Role                     | Status                                       |
| ----------------------------------------------------------------------------------------------------- | ------------------------ | -------------------------------------------- |
| May run `business_id_for_booking`, `business_id_for_booking_reference` and `business_id_for_checkout` | `app_api`                | with the public pages change; not written    |
| May run `business_id_for_payment_account` and `business_id_for_payment`                               | `app_api`                | with the payment notices change; not written |
| A separate login for the scheduled jobs, the only role that may run `all_business_ids`                | new                      | not decided                                  |
| Move the refund path to the operations of 0041: open the gate, switch the triggers on, add a caller   | `app_api`, `app_refunds` | later changes; not written                   |
| Row policies on each business table, reading the setting `app.business_id`                            | `app_api`                | a later part of step 2                       |
| Stop bypassing row security                                                                           | `app_api`                | the last part of step 2, after the policies  |
| Separate roles for ownership and migration                                                            | new                      | not decided                                  |

## Deployed state

A hosted database holds the repository contract only for the migrations it has applied. A grant counts as deployed
only once it has been checked on that database. Matching counts of readable or writable tables do not verify column
grants.

The deployed state of each hosted database is recorded in the private project tracker, with the date and the query
used: applied migrations, the rights of the provider's own roles, default privileges and any open exposure. This
public repository does not record them.

### Database roles and API keys

A role's rights in SQL are not the same as what one of the hosting provider's API keys can do. A key reaches the
database only through the provider's Data API, which signs in as `authenticator` and switches to `anon`,
`authenticated` or `service_role`. It reaches only the schemas the Data API exposes. Whether the Data API is on,
which schemas it exposes and who holds the keys are project settings, not migrations, so they belong to the deployed
state.

## The private lookups

Migration 0038 adds the schema `app_private` with eleven functions. Ten find a business from something the program
holds before it knows the business (a web address name, an invitation secret, a checkout), or list businesses, and
return identifiers only. The eleventh, and the one 0040 adds, answer yes or no. They run with the owner's rights and
an empty search path. They exist so that, once row policies apply to `app_api`, it can still start from those values
without reading another business's rows.

The refund functions of 0041 are in the same schema and are described in "The refund roles".

Which role may run each lookup is in the register above, including the standing limits. A migration grants a lookup
only when it adds the lookup's first caller, and the register and the table below change in the same pull request. `GRANTED_TO_APP_API` in
`tests/test_business_lookups_postgres.py` names exactly the granted lookups and the test fails on any other.

A caller that has a lookup's answer names the business for the transaction with `postgres.set_business`. The signed-in
screens, sign-up and invitation links do so. The public booking pages, jobs, payment notices and emails do not yet.

### Naming the business: what it does and what stays

`postgres.set_business` records which business a transaction acts for. It does not enforce access. The only
row policies that read it are those for `refund_ops`, and `app_api` still skips row security, so a statement that ignores
it succeeds.

Current intent, until the architecture owner decides otherwise:

- The call sites in the owner, billing, payment and invitation code are meant to **stay**, as explicit calls beside
  the lookup that finds the business. They are not temporary.
- Their membership and action checks, and their explicit business filters, stay exactly as they are.
- `Database.business_connection` opens a transaction that names its business before the first statement, and refuses a
  missing or malformed identifier. It uses `set_business`, so there is one setting and one way to write it. It is for
  code that already holds a business it has checked the right to; it does not check that right. Nothing calls it yet.
- Moving an existing call site to it, or removing one, is a separate decision. Before any such change, a login that
  does not skip row security must be shown refusing another business's rows on each affected path, and the new route
  must make the same decisions as the checks it replaces.

### Who calls each lookup, and why

| Lookup                                                                                     | Caller                                                                                               | Why it is needed                                                 |
| ------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------- |
| `business_id_for_member`                                                                   | owner, billing and payment screens                                                                   | find the business a signed-in member belongs to                  |
| `business_ids_for_user`                                                                    | the business list; the sign-up check that an account has no business yet                             | what a signed-in account belongs to                              |
| `business_id_for_invitation`                                                               | invitation preview and accept                                                                        | route a link to its business                                     |
| `business_id_for_slug`                                                                     | sign-up (is the name free); the public booking page                                                  | a web address name names one business                            |
| `business_id_for_booking`, `business_id_for_booking_reference`, `business_id_for_checkout` | customer manage page; checkout return                                                                | the customer holds only an identifier, a reference or a checkout |
| `business_id_for_payment_account`, `business_id_for_payment`                               | payment notices                                                                                      | the notice carries a payment account or payment, not a business  |
| `all_business_ids`                                                                         | reminder and trial-email jobs                                                                        | visit each business, one at a time                               |
| `staff_email_in_use`                                                                       | sending a staff invitation, after the owner check                                                    | refuse an address already linked to any business; see below      |
| `google_account_in_use`                                                                    | Google disconnect (the check is not needed if the Google account rule below is enforced by an index) | do not revoke a Google grant another business still uses         |

`all_business_ids` is never granted to the web login; see "Standing limits". `google_account_in_use` checks across
every business, so it needs a specific written reason before it is granted to the web login.

### The staff invitation address check

Sending a staff invitation refuses an address already linked to any business: an owner's sign-in address, an accepted
invitation, or a pending one that has not run out. That question reads across every business, which `app_api` will not
be able to do once row security applies to it. `staff_email_in_use` (0040) answers it with true or false and nothing
else: not which business, nor why. For an address that is not lower case, free of white space and 3 to 254 characters
it answers null, which is no decision, and `booking/team.py` refuses on null.

Why `app_api` may run it, and what that allows:

- The caller is `TeamService.invite`, which asks only after it has checked that the account owns the business, the
  plan includes staff and the address is not already invited there. No API route exposes the lookup by itself.
- It does not authorise anything. The database cannot tell who is asking: `app_api` can put any address to it. That is
  accepted for this one yes-or-no question, and it gives no protection if the API's own login is taken over.
- The limits on invitations stay in force. The program does not log the address or the answer.

It is a check, not a uniqueness rule. Two gaps remain, each shown by a test in
`tests/test_staff_email_lookup_postgres.py`, and both need a decision before launch:

- **Sending an expired invitation again** does not repeat the check, so two businesses can each hold an open
  invitation for one address.
- **Two businesses inviting one address at the same moment** can both pass the check before either has saved.

A person can still join only one business: the unique rule on `business_members.user_id` holds at acceptance.

### The Google account rule

Each business links at most one Google account, and **each Google account (identified by its verified OpenID Connect
`sub` claim) can be linked to at most one business** (0042).

Migration 0042 enforces this across `google_connections` (`google_connections_account_sub_key`) and
`google_account_claims` (`account_sub` primary key). Disconnecting or replacing an account reserves `account_sub` with
`state = 'revoking'` and a unique `operation_id` before Google is called; confirmed revocation transitions the row to
`state = 'revoked'` with `revoked_at`, forming a durable revocation boundary so an overlapping OAuth exchange must
reauthorize rather than appear working. `app_private.claim_google_account` performs the claim and boundary check under
`app.business_id` without broad cross-tenant `SELECT` grants. `google_account_in_use` stays ungranted.

### The invitation lookup routes; it does not authorise

`business_id_for_invitation` finds the business an invitation secret belongs to, whatever the invitation's state: it
may answer for an expired or withdrawn one. It decides where the request goes, not whether acceptance is allowed.
It is deliberately not filtered by expiry: that would stop the account that already accepted from repeating a
successful acceptance after the expiry, and expiry does not cover a withdrawn invitation. Acceptance itself must
refuse an expired pending invitation, a withdrawn one, and any account other than the one that accepted. When the
lookup is wired in, tests must show that.

## Changing authority

A pull request that changes what any role may do updates the register in the same change, and says which rows it
changes and why. A migration that adds a table grants `app_api` only what the code uses, and revokes the public
roles. A migration that adds a `businesses` column the API changes grants update on that column. Add both to the
test.

## Checking the privileges yourself

Run `scripts/check_database_authority.sql` as the database owner. It only reads. It shows role memberships with what
each allows, every grant written on a table, view or column, and what each role can actually write.

```bash
psql "<owner connection string>" -f scripts/check_database_authority.sql
```
