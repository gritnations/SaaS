#!/usr/bin/env bash
# Upgrade a database that already holds two businesses, then check it under limited logins, in a fresh container.
#
#   bash scripts/upgrade_check.sh      (from the repository root; needs Docker, openssl and the dev requirements)
#
# Starts a throwaway PostgreSQL with TLS, runs tests/test_upgrade_isolation_postgres.py against it, prints a record
# (commit, image, version, ledger, logins, counts) and removes the container, whatever the result. The result is a
# failure if a test fails, if any test is skipped, or if none ran. CI runs this same script.
set -euo pipefail

image="postgres:17" # the hosted databases' major version
name="upgrade-check-$$-$RANDOM"
python="${PYTHON:-python}"
work="$(mktemp -d)"
commit="$(git rev-parse HEAD)$(test -z "$(git status --porcelain)" || echo ', with uncommitted changes')"
export MSYS_NO_PATHCONV=1 # Git Bash on Windows: leave the arguments below as they are

cleanup() {
  docker rm --force --volumes "$name" >/dev/null 2>&1 || true
  rm -rf "$work" upgrade-check.xml
}
trap cleanup EXIT

query() {
  docker exec "$name" psql -U postgres -d "$1" -X -A -t -v ON_ERROR_STOP=1 -c "$2"
}

POSTGRES_PASSWORD="$(openssl rand -hex 24 | tr -d '\r\n')"
export POSTGRES_PASSWORD
docker run --detach --name "$name" --publish 127.0.0.1::5432 --env POSTGRES_PASSWORD "$image" >/dev/null
# Ask over TCP: the temporary server the image runs while initialising listens on a socket only.
for _ in $(seq 60); do
  docker exec "$name" pg_isready -q -h 127.0.0.1 -U postgres && break
  sleep 1
done
docker exec "$name" pg_isready -h 127.0.0.1 -U postgres

# The program refuses an unencrypted connection, so give the server a certificate.
(cd "$work" && openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=localhost \
  -keyout server.key -out server.crt 2>/dev/null)
for file in server.crt server.key; do
  docker exec --interactive --user postgres "$name" sh -c "umask 077; cat > \"\$PGDATA/$file\"" <"$work/$file"
done
query postgres "ALTER SYSTEM SET ssl = on" >/dev/null
query postgres "SELECT pg_reload_conf()" >/dev/null

port="$(docker port "$name" 5432/tcp | head -n 1 | sed 's/.*://' | tr -d '\r')"
result=0
UPGRADE_TEST_SERVER_URL="postgresql://postgres:$POSTGRES_PASSWORD@127.0.0.1:$port/postgres?sslmode=require" \
  "$python" -m pytest -q -rs --tb=short --junitxml=upgrade-check.xml tests/test_upgrade_isolation_postgres.py ||
  result=$?

record="$work/record.md"
{
  echo "## Upgrade and isolation check"
  echo
  echo "- Commit checked out: $commit"
  test -z "${PR_HEAD_SHA:-}" || echo "- Pull request head: $PR_HEAD_SHA"
  echo "- Image: $image, $(docker image inspect --format '{{index .RepoDigests 0}}' "$image")"
  echo "- Server: $(query postgres 'SELECT version()')"
} >"$record"
if [ "$(query postgres "SELECT count(*) FROM pg_database WHERE datname = 'upgrade_check'")" = 1 ]; then
  {
    echo "- Ledger: $(query upgrade_check "SELECT count(*) || ' files, latest ' || max(version) FROM schema_migrations")"
    echo "- Logins:"
    query upgrade_check "SELECT '  - ' || rolname || ': superuser ' || rolsuper || ', skips row security ' ||
      rolbypassrls || ', tables owned ' || (SELECT count(*) FROM pg_class c WHERE c.relowner = r.oid
      AND c.relkind = 'r') FROM pg_roles r WHERE rolname IN ('upgrade_migrator', 'app_api', 'isolation_check')
      ORDER BY rolname"
  } >>"$record" || result=1
fi
"$python" - upgrade-check.xml >>"$record" <<'PYTHON' || result=1
import sys
from xml.etree import ElementTree

suite = ElementTree.parse(sys.argv[1]).getroot().find("testsuite")
total, failed, errors, skipped = (int(suite.get(key)) for key in ("tests", "failures", "errors", "skipped"))
passed = total - failed - errors - skipped
print(f"- Tests: {passed} passed, {failed} failed, {errors} errors, {skipped} skipped")
sys.exit(0 if passed and passed == total else 1)
PYTHON

docker rm --force --volumes "$name" >/dev/null
if docker container inspect "$name" >/dev/null 2>&1; then
  echo "- Container: STILL PRESENT" >>"$record"
  result=1
else
  echo "- Container: removed" >>"$record"
fi
test "$result" = 0 && echo "- Result: PASS" >>"$record" || echo "- Result: FAIL" >>"$record"
echo
cat "$record"
test -z "${GITHUB_STEP_SUMMARY:-}" || cat "$record" >>"$GITHUB_STEP_SUMMARY"
exit "$result"
