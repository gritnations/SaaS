# Database authority

What each database role may do, and why. This is the one register of database access: a role, grant or bypass is
recorded here and nowhere else, and other sections and documents point here.

Three kinds of fact are kept apart:

- **Built by the migrations.** What `migrations/` grants. CI and local test databases hold only this.
  `tests/test_app_api_role_postgres.py` checks `app_api` against it on a real PostgreSQL database.
- **Measured on the hosted databases.** Read-only queries on the main and staging databases, 15 December 2026. The
  hosting provider also creates and manages roles of its own there.
- **Proposed.** Not in any database yet. Listed under "Proposed changes".

## The register

### Every role today

| Role                                                                                 | Who uses it                                                                                   | Read                             | Write                                                        | Execute                                       | Inherited access and switching                                                                                                                                                        | Row security                            |
| ------------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------- | -------------------------------- | ------------------------------------------------------------ | --------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------- |
| The database owner (`postgres` on the hosted databases)                              | `scripts/migrate.py`, and people administering the database                                   | every table                      | every table; changes the schema                              | every function it owns                        | On the hosted databases it inherits `anon`, `authenticated`, `service_role`, `authenticator` and the built-in read-all-data role. It may switch to `app_api` but does not inherit it. | bypasses                                |
| `app_api`                                                                            | the API, through `DATABASE_URL`                                                               | the tables below                 | the tables below                                             | no function; may use the schema `app_private` | member of no role; does not inherit (0037)                                                                                                                                            | bypasses, until the last part of step 2 |
| `PUBLIC`                                                                             | every role                                                                                    | no table                         | no table                                                     | no function in `app_private`                  | none                                                                                                                                                                                  | not applicable                          |
| `anon`, `authenticated`                                                              | the hosting provider's data interface, for browser requests; this platform does not call it   | no table                         | no table                                                     | no function in `app_private`                  | none                                                                                                                                                                                  | applies; no policies, so no rows        |
| `service_role`                                                                       | the hosting provider's data interface with its secret key; this platform does not use the key | main: every table. Staging: none | main: every table. Staging: may empty every table (truncate) | not recorded                                  | none                                                                                                                                                                                  | bypasses                                |
| `authenticator`                                                                      | the hosting provider's data interface login                                                   | no table                         | no table                                                     | not recorded                                  | may switch to `anon`, `authenticated` and `service_role`                                                                                                                              | not applicable                          |
| `supabase_admin`, `supabase_auth_admin`, `supabase_read_only_user`, `dashboard_user` | the hosting provider: administration, the sign-in service, read-only access, its dashboard    | not recorded table by table      | not recorded table by table                                  | not recorded                                  | `supabase_admin` is a superuser; `supabase_read_only_user` reads every table and bypasses row security                                                                                | as noted                                |

CI and local test databases have only the database owner, `app_api`, `PUBLIC`, `anon` and `authenticated`. The
`service_role`, `authenticator` and provider rows are measured on the hosted databases only.

Ownership and migration are not yet separate roles.

`app_api` can log in. It is not a superuser, cannot create roles or databases, does not replicate, does not inherit,
is a member of no role, owns nothing and cannot create objects in the public schema. It bypasses row-level security:
there are no row policies yet, so which business a request may reach is decided in the application code.

### What `app_api` may do on each table

| Table                | Privileges                                           | Why                                                   |
| -------------------- | ---------------------------------------------------- | ----------------------------------------------------- |
| `businesses`         | select, insert; update on listed columns             | Sign-up creates one; settings, plans and payments     |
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
| `google_connections` | select, insert, update, delete                       | A business's Google connection                        |
| `google_sign_ins`    | select, insert, delete                               | A sign-in under way                                   |
| `schema_migrations`  | none                                                 | The migration record                                  |

The `businesses` columns it may update are listed in `migrations/0037_app_api_authority.sql`. The identifier, `slug`,
`time_zone` and `currency` are not among them. Measured on both hosted databases, `app_api` can read 15 of the 18
tables and write to 17, which matches this table.

### Where the hosted databases differ from the migrations

Measured 15 December 2026, read-only.

| Fact                                                              | Main database                                                                                 | Staging database                                              |
| ----------------------------------------------------------------- | --------------------------------------------------------------------------------------------- | ------------------------------------------------------------- |
| Migrations applied                                                | 36, up to 0036                                                                                | 37, up to 0037                                                |
| `app_api` inherits the roles it is granted                        | yes, because 0037 is not applied                                                              | no                                                            |
| The schema `app_private` (0038)                                   | absent                                                                                        | absent                                                        |
| `service_role` on the 18 tables                                   | read, write and empty                                                                         | empty only                                                    |
| Defaults for new objects the owner creates in `public`            | `anon`, `authenticated` and `service_role` get every right on tables, sequences and functions | on tables only: truncate, references, trigger and maintenance |
| Defaults for new objects the provider's admin creates in `public` | `anon`, `authenticated` and `service_role` get every right                                    | the same                                                      |
| Row security                                                      | on for all 18 tables, no policies                                                             | the same                                                      |

Each migration revokes `anon` and `authenticated` from the tables it adds, which undoes those defaults for them. It
does not revoke `service_role`, so that role keeps what the defaults gave it.

### Proposed changes

None of these is in any database. The last two rows limit future grants to the web login; the tests fail if either
lookup is granted to `app_api`.

| Change                                                                                                             | Role      | Status                                                                                     |
| ------------------------------------------------------------------------------------------------------------------ | --------- | ------------------------------------------------------------------------------------------ |
| May run `business_id_for_member`, `business_ids_for_user`, `business_id_for_invitation` and `business_id_for_slug` | `app_api` | migration 0039, in an open pull request                                                    |
| May run `business_id_for_booking`, `business_id_for_booking_reference` and `business_id_for_checkout`              | `app_api` | with the public pages change; not written                                                  |
| May run `business_id_for_payment_account` and `business_id_for_payment`                                            | `app_api` | with the payment notices change; not written                                               |
| A separate login for the scheduled jobs, the only role that may run `all_business_ids`                             | new       | not decided                                                                                |
| Row policies on each business table, reading the setting `app.business_id`                                         | `app_api` | a later part of step 2                                                                     |
| Stop bypassing row security                                                                                        | `app_api` | the last part of step 2, after the policies                                                |
| Separate roles for ownership and migration                                                                         | new       | not decided                                                                                |
| Never may run `all_business_ids`: the web login does not visit every business                                      | `app_api` | a limit on every future grant                                                              |
| Whether it may run `google_account_in_use`                                                                         | `app_api` | undecided; not granted until a caller and reason are agreed; see "The Google account rule" |

### Found and not yet decided

- `service_role` can read, write and empty every table on the main database, and empty every table on staging. This
  platform does not use it, but anyone holding the provider's secret key could.
- New objects the owner creates in `public` on the main database are open to `anon`, `authenticated` and
  `service_role` by default. Migrations undo this for `anon` and `authenticated`, table by table.
- On the main database `app_api` still inherits roles it is granted, until 0037 is applied there.

## The private lookups

Migration 0038 adds the schema `app_private` with eleven functions. Each finds a business from something the program
holds before it knows the business (a web address name, an invitation secret, a checkout) and returns identifiers
only. They run with the owner's rights and an empty search path. They exist so that, once row policies apply to
`app_api`, it can still start from those values without reading another business's rows.

Which role may run each lookup is in the register above. A migration grants a lookup only when it adds the lookup's
first caller, and the register and the table below change in the same pull request. `GRANTED_TO_APP_API` in
`tests/test_business_lookups_postgres.py` names exactly the granted lookups and the test fails on any other.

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
| `google_account_in_use`                                                                    | Google disconnect (the check is not needed if the Google account rule below is enforced by an index) | do not revoke a Google grant another business still uses         |

A check across every business, such as `all_business_ids` or `google_account_in_use`, needs a specific written
reason before it is granted to the web login.

### The Google account rule

Today each business links at most one Google account (one row per business), and nothing stops the same Google
account being linked to several businesses. The intended rule is different: **a Google account can be linked to only
one business**. "Each business links one Google account" already holds and is not the rule being added.

Enforcing the intended rule belongs to the pull request that wires the connection flow. Proposed: a unique index on
the lower-cased account email. PostgreSQL does not filter a unique index by row security, so it holds across
businesses without any lookup, and a disconnect then never needs to ask whether another business uses the account.
Any duplicates already in a database must be checked before the index is added. Until then `google_account_in_use`
stays ungranted, and if the index makes it unnecessary it is removed rather than granted.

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
