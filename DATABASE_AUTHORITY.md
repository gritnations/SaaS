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
only. They run with the owner's rights and an empty search path. Only `app_api` may use the schema or run them.
The signed-in screens, sign-up and invitation links call them, then name the business for the transaction with
`postgres.set_business`. The public booking pages, jobs, payment notices and emails do not yet. They exist so that, once row policies apply to `app_api`, it can still start from those
values without reading another business's rows.

## Adding a table or a column

A migration that adds a table grants `app_api` only what the code uses, and revokes the public roles. A migration that
adds a `businesses` column the API changes grants update on that column. Add both to the test.

## Checking the privileges yourself

Run `scripts/check_database_authority.sql` as the database owner. It only reads. It shows role memberships with what
each allows, every grant written on a table, view or column, and what each role can actually write.

```bash
psql "<owner connection string>" -f scripts/check_database_authority.sql
```
