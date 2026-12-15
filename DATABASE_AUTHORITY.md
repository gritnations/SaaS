# Database authority

What each database role may do, and why. The migrations are the source; `tests/test_app_api_role_postgres.py`
checks the role against this list on a real PostgreSQL database.

## Roles

| Authority | Role today         | What it does                                                          |
| --------- | ------------------ | --------------------------------------------------------------------- |
| Ownership | the database owner | Owns the tables                                                       |
| Migration | the database owner | Applies `migrations/` with `scripts/migrate.py`                       |
| Runtime   | `app_api`          | The API's connection: reads and changes rows, within the grants below |

Ownership and migration are not yet separate roles.

`app_api` can log in. It is not a superuser, cannot create roles or databases, does not replicate, does not inherit,
is a member of no role, owns nothing and cannot create objects in the public schema. It bypasses row-level security: there are no row
policies yet, so which business a request may reach is decided in the application code.

## What `app_api` may do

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
`time_zone` and `currency` are not among them.

The public roles (`PUBLIC`, `anon`, `authenticated`) hold no table or column privilege.

## The private lookups

Migration 0038 adds the schema `app_private` with eleven functions. Each finds a business from something the program
holds before it knows the business (a web address name, an invitation secret, a checkout) and returns identifiers
only. They run with the owner's rights and an empty search path. They exist so that, once row policies apply to
`app_api`, it can still start from those values without reading another business's rows.

**Only the lookups named in the table below are granted, and only to `app_api`.** `app_api` may use the schema, which
every grant needs and which exposes nothing alone. A migration grants a lookup to `app_api` only when it adds the lookup's first caller, and the reason
is written in the table below in the same pull request. `GRANTED_TO_APP_API` in
`tests/test_business_lookups_postgres.py` names exactly the granted lookups and the test fails on any other.

A caller that has a lookup's answer names the business for the transaction with `postgres.set_business`. The signed-in
screens, sign-up and invitation links do so. The public booking pages, jobs, payment notices and emails do not yet.

### Naming the business: what it does and what stays

`postgres.set_business` records which business a transaction acts for. It does not enforce access. No row policy
reads it yet and `app_api` still skips row security, so a statement that ignores it succeeds.

Current intent, until the architecture owner decides otherwise:

- The call sites in the owner, billing, payment and invitation code are meant to **stay**, as explicit calls beside
  the lookup that finds the business. They are not temporary.
- Their membership and action checks, and their explicit business filters, stay exactly as they are.
- Moving the setting behind a shared boundary, or removing a call site, is a separate decision. No follow-up change is
  planned. Before any such change, a login that does not skip row security must be shown refusing another
  business's rows on each affected path, and the new route must make the same decisions as the checks it replaces.

### Who may call each lookup, and why

| Lookup                                                                                     | Caller                                                                                               | Why it is needed                                                 | Web login     | Granted in                               |
| ------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------- | ------------- | ---------------------------------------- |
| `business_id_for_member`                                                                   | owner, billing and payment screens                                                                   | find the business a signed-in member belongs to                  | yes           | 0039                                     |
| `business_ids_for_user`                                                                    | the business list; the sign-up check that an account has no business yet                             | what a signed-in account belongs to                              | yes           | 0039                                     |
| `business_id_for_invitation`                                                               | invitation preview and accept                                                                        | route a link to its business                                     | yes           | 0039                                     |
| `business_id_for_slug`                                                                     | sign-up (is the name free); the public booking page                                                  | a web address name names one business                            | yes           | 0039 (sign-up); the public page later    |
| `business_id_for_booking`, `business_id_for_booking_reference`, `business_id_for_checkout` | customer manage page; checkout return                                                                | the customer holds only an identifier, a reference or a checkout | yes           | not yet                                  |
| `business_id_for_payment_account`, `business_id_for_payment`                               | payment notices                                                                                      | the notice carries a payment account or payment, not a business  | yes           | not yet                                  |
| `all_business_ids`                                                                         | reminder and trial-email jobs                                                                        | visit each business, one at a time                               | no: jobs only | not until a login for the jobs exists    |
| `google_account_in_use`                                                                    | Google disconnect (the check is not needed if the Google account rule below is enforced by an index) | do not revoke a Google grant another business still uses         | undecided     | not until a caller and reason are agreed |

"Not yet" means proposed: the caller is named from the code, and the grant arrives with the pull request that wires
the caller in. A number is the migration that granted it. A check across every business, such as `google_account_in_use`, needs a specific written reason
before it is granted to the web login.

### Not yet covered: the staff invitation address check

Sending a staff invitation checks that the address is not already linked to any business or invitation
(`booking/team.py`). That reads across every business and no lookup covers it. While `app_api` skips row security it
works. Before it stops skipping, the check needs its own lookup or another way to hold across businesses, and a
specific written reason before it is granted to the web login. It is not granted or built here.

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

## Adding a table or a column

A migration that adds a table grants `app_api` only what the code uses, and revokes the public roles. A migration that
adds a `businesses` column the API changes grants update on that column. Add both to the test.

## Checking the privileges yourself

Run `scripts/check_database_authority.sql` as the database owner. It only reads. It shows role memberships with what
each allows, every grant written on a table, view or column, and what each role can actually write.

```bash
psql "<owner connection string>" -f scripts/check_database_authority.sql
```
