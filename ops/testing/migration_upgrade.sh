#!/usr/bin/env bash
# Base-to-candidate migration upgrade gate.
#
# Builds a disposable database on the job's claimed PostgreSQL, migrates it
# with the *base* revision, seeds representative data through base service
# entrypoints plus the base's populated Phase 1A fixture (byte/audit-chain
# witnesses), migrates it forward with the candidate while staging one
# representative synthetic row graph into every model the candidate adds
# (each at the first migration state where it exists, through historical
# models), then verifies data preservation, protected-field transformation,
# FORCE RLS, tenant denial, audit integrity, grants, every staged row's
# readback and encrypted round trip, and migration drift.
#
# Database inputs are passed by the checked driver from its live grant:
# POSTGRES_CONTAINER, POSTGRES_PASSWORD, the CLINIC_*_PASSWORD role secrets and
# the APP, MIGRATION, LOCKS and TEST_SUPERUSER database URLs.
# Usage: migration_upgrade.sh <base_sha> <checked-python> <absolute-uv> <artifact>
set -euo pipefail

readonly base_sha="${1:?base SHA required}"
readonly checked_python="${2:?checked Python required}"
readonly uv_bin="${3:?absolute uv required}"
readonly work_root="${4:?artifact path required}"
readonly project_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)"
readonly base_worktree="$work_root/base"
readonly base_python="$base_worktree/.venv/bin/python"
readonly guard="$project_root/ops/testing/pidfd_preflight.py"
readonly upgrade_db="upgrade_rc_$$"
readonly seed_file="$work_root/seed.json"
readonly domain_seed_file="$work_root/domain-seed.json"
readonly witness_file="$work_root/witness-before.json"
: "${TEST_SUPERUSER_DATABASE_URL:?clinic_super URL required for the witness census}"

mkdir -p "$work_root"

# Derive upgrade-DB DSNs from the claimed environment: same role
# credentials, host, port and TLS parameters, different database name.
owner_dsn="${MIGRATION_DATABASE_URL%%\?*}"
owner_query=""
case "$MIGRATION_DATABASE_URL" in
    *\?*) owner_query="?${MIGRATION_DATABASE_URL#*\?}" ;;
esac
owner_dsn="${owner_dsn%/*}/$upgrade_db$owner_query"
app_dsn="${APP_DATABASE_URL%%\?*}"
app_query=""
case "$APP_DATABASE_URL" in
    *\?*) app_query="?${APP_DATABASE_URL#*\?}" ;;
esac
app_dsn="${app_dsn%/*}/$upgrade_db$app_query"
# Every Django process needs its clinic_lock session DSN (no fallback);
# children inherit it for the upgrade database.
lock_dsn="${LOCKS_DATABASE_URL:?LOCKS_DATABASE_URL required}"
lock_dsn="${lock_dsn%%\?*}"
lock_query=""
case "$LOCKS_DATABASE_URL" in
    *\?*) lock_query="?${LOCKS_DATABASE_URL#*\?}" ;;
esac
export LOCKS_DATABASE_URL="${lock_dsn%/*}/$upgrade_db$lock_query"
# Service principals authenticate as the clinic_agent login (session_user is
# their registered identity); the stager writes their records over it, as
# service_principal_context does. An unset password gets a run-local one.
agent_password_generated=0
if [ -z "${CLINIC_AGENT_PASSWORD:-}" ]; then
    CLINIC_AGENT_PASSWORD="$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')"
    agent_password_generated=1
fi
export CLINIC_AGENT_PASSWORD
agent_dsn="postgresql://clinic_agent:$CLINIC_AGENT_PASSWORD@${owner_dsn#*@}"

psql_super() {
    docker exec -i -e PGPASSWORD="$POSTGRES_PASSWORD" \
        -e CLINIC_OWNER_PASSWORD -e CLINIC_APP_PASSWORD \
        -e CLINIC_SUPER_PASSWORD -e CLINIC_LOCK_PASSWORD -e CLINIC_AGENT_PASSWORD \
        "$POSTGRES_CONTAINER" \
        psql -v ON_ERROR_STOP=1 -h 127.0.0.1 -U postgres "$@"
}

# Cleanup is armed before any resource exists so every failure path drops
# only what this run created; the original exit status is preserved.
db_created=0
worktree_added=0
secret_dir="${RUNNER_TEMP:-/tmp}/migration-upgrade-secrets.$$"
cache_dir="${RUNNER_TEMP:-/tmp}/migration-upgrade-cache.$$"
cleanup() {
    rc=$?
    trap - EXIT
    if [ "$worktree_added" = 1 ]; then
        git -C "$project_root" worktree remove --force "$base_worktree" || true
    fi
    if [ "$db_created" = 1 ]; then
        psql_super -d postgres -qc "DROP DATABASE IF EXISTS $upgrade_db" || true
    fi
    rm -rf "$secret_dir" "$cache_dir"
    # The run-local clinic_agent password must not outlive the run: clear it
    # and prove the role holds no password, on success and on failure.
    if [ "$agent_password_generated" = 1 ]; then
        psql_super -d postgres -qc "ALTER ROLE clinic_agent PASSWORD NULL" || rc=1
        if [ "$(psql_super -d postgres -tAc \
            "SELECT rolpassword IS NULL FROM pg_authid WHERE rolname='clinic_agent'")" != t ]; then
            echo "migration-upgrade: clinic_agent still holds the run-local password" >&2
            rc=1
        else
            echo "migration-upgrade: run-local clinic_agent password removed"
        fi
    fi
    exit $rc
}
trap cleanup EXIT

echo "== check out base $base_sha =="
git -C "$project_root" worktree add --detach "$base_worktree" "$base_sha"
worktree_added=1

echo "== sync base dependencies =="
(cd "$base_worktree" && env -u PYTHONPATH "$uv_bin" --no-config sync \
    --locked --all-groups --no-python-downloads \
    --cache-dir "$cache_dir" --python "$(realpath "$checked_python")" --quiet)
(cd "$base_worktree" && env -u PYTHONPATH "$base_python" "$guard")

echo "== create upgrade database $upgrade_db =="
psql_super -d postgres -qc "CREATE DATABASE $upgrade_db"
db_created=1
psql_super -d "$upgrade_db" \
    -v database_name="$upgrade_db" -v app_schema="clinic_app" \
    -f - < "$project_root/ops/db/bootstrap.sql"

# The KEK dir must live outside work_root: the workflow publishes work_root
# as an artifact and key material must never land in retained evidence.
mkdir -m 0700 -p "$secret_dir"
head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' > "$secret_dir/tenant-kek.secret"
chmod 600 "$secret_dir/tenant-kek.secret"
# Witness attachment objects and the fixture key probe stay private too.
readonly attachment_root="$secret_dir/attachments"
mkdir -m 0700 "$attachment_root"

echo "== migrate at base revision =="
(cd "$base_worktree" && env -u PYTHONPATH \
    APP_DATABASE_URL="$owner_dsn" \
    CLINIC_DATA_MODE="synthetic" \
    CLINIC_SECRET_BACKEND="synthetic-file" \
    CLINIC_SECRET_DIR="$secret_dir" \
    DJANGO_SETTINGS_MODULE="config.settings.base" \
    "$base_python" "$guard" --manage migrate --no-input)

echo "== seed representative data at base revision =="
(cd "$base_worktree" && env -u PYTHONPATH \
    APP_DATABASE_URL="$owner_dsn" \
    CLINIC_DATA_MODE="synthetic" \
    CLINIC_SECRET_BACKEND="synthetic-file" \
    CLINIC_SECRET_DIR="$secret_dir" \
    DJANGO_SETTINGS_MODULE="config.settings.base" \
    EHR_ATTACHMENT_ROOT="$attachment_root" \
    UPGRADE_APP_DATABASE_URL="$app_dsn" \
    UPGRADE_PRIVATE_DIR="$secret_dir" \
    UPGRADE_WITNESS_FILE="$witness_file" \
    UPGRADE_SEED_FILE="$seed_file" \
    UPGRADE_HELPER_ROOT="$project_root" \
    "$base_python" "$guard" --manage shell \
        < "$project_root/ops/testing/migration_upgrade_seed.py")

echo "== install the envelope boundary, then issue the tenant DEK =="
# Bases that already ship tenancy.0003 install the boundary during the
# base migrate, and the seed already issued a DEK through the owner
# boundary; only pre-envelope bases need the dedicated install + issue.
if ! psql_super "$upgrade_db" -tAc \
    "SELECT 1 FROM clinic_app.django_migrations WHERE app='tenancy' AND name LIKE '0003%'" \
    | grep -q 1; then
    (cd "$project_root" && env \
        APP_DATABASE_URL="$owner_dsn" \
        CLINIC_DATA_MODE="synthetic" \
        DJANGO_SETTINGS_MODULE="config.settings.base" \
        "$checked_python" "$guard" --manage migrate tenancy 0003 --no-input)
    # A tenant DEK must exist before the protected-field backfill can
    # encrypt existing plaintext rows; issue it through the supported
    # owner boundary.
    (cd "$project_root" && env \
        APP_DATABASE_URL="$owner_dsn" \
        CLINIC_DATA_MODE="synthetic" \
        CLINIC_SECRET_BACKEND="synthetic-file" \
        CLINIC_SECRET_DIR="$secret_dir" \
        DJANGO_SETTINGS_MODULE="config.settings.base" \
        UPGRADE_SEED_FILE="$seed_file" \
        "$checked_python" "$guard" --manage shell <<'PYEOF'
import json
import os
from uuid import UUID

from apps.tenancy.envelope import issue_tenant_key
from django.db import connection, transaction

organization_id = UUID(
    json.loads(open(os.environ["UPGRADE_SEED_FILE"]).read())["organization_id"]
)
with transaction.atomic(), connection.cursor() as cursor:
    cursor.execute(
        "SELECT pg_catalog.set_config('app.current_tenant', %s, true)",
        [str(organization_id)],
    )
    issued = issue_tenant_key()
print(f"tenant DEK issued for {organization_id}: version {issued}")
PYEOF
)
fi

echo "== migrate forward with the candidate, staging every new domain =="
(cd "$project_root" && env \
    AGENT_DATABASE_URL="$agent_dsn" \
    APP_DATABASE_URL="$owner_dsn" \
    CLINIC_DATA_MODE="synthetic" \
    CLINIC_SECRET_BACKEND="synthetic-file" \
    CLINIC_SECRET_DIR="$secret_dir" \
    DJANGO_SETTINGS_MODULE="config.settings.base" \
    UPGRADE_SEED_FILE="$seed_file" \
    UPGRADE_DOMAIN_SEED_FILE="$domain_seed_file" \
    "$checked_python" "$guard" --manage shell --no-imports -c \
        'from ops.testing.migration_upgrade_stages import main; raise SystemExit(main())')

# Provider MAC secrets enter the database only by COPY from the secret store.
echo "== provision provider MAC secrets =="
(cd "$project_root" && env \
    APP_DATABASE_URL="$owner_dsn" \
    CLINIC_DATA_MODE="synthetic" \
    CLINIC_SECRET_BACKEND="synthetic-file" \
    CLINIC_SECRET_DIR="$secret_dir" \
    DJANGO_SETTINGS_MODULE="config.settings.base" \
    "$checked_python" "$guard" --manage provision_comms_mac_secrets)

echo "== verify preserved data, transform, and boundaries =="
(cd "$project_root" && env \
    APP_DATABASE_URL="$owner_dsn" \
    CLINIC_DATA_MODE="synthetic" \
    CLINIC_SECRET_BACKEND="synthetic-file" \
    CLINIC_SECRET_DIR="$secret_dir" \
    DJANGO_SETTINGS_MODULE="config.settings.base" \
    EHR_ATTACHMENT_ROOT="$attachment_root" \
    UPGRADE_APP_DATABASE_URL="$app_dsn" \
    UPGRADE_PRIVATE_DIR="$secret_dir" \
    UPGRADE_WITNESS_FILE="$witness_file" \
    UPGRADE_SEED_FILE="$seed_file" \
    UPGRADE_DOMAIN_SEED_FILE="$domain_seed_file" \
    "$checked_python" "$guard" --manage shell \
        < "$project_root/ops/testing/migration_upgrade_verify.py")

echo "== confirm no migration drift =="
(cd "$project_root" && env \
    APP_DATABASE_URL="$owner_dsn" \
    DJANGO_SETTINGS_MODULE="config.settings.base" \
    "$checked_python" "$guard" --manage makemigrations --check --dry-run)

echo "== scan published files for live secrets =="
(cd "$project_root" && env \
    APP_DATABASE_URL="$owner_dsn" \
    CLINIC_DATA_MODE="synthetic" \
    CLINIC_SECRET_BACKEND="synthetic-file" \
    CLINIC_SECRET_DIR="$secret_dir" \
    DJANGO_SETTINGS_MODULE="config.settings.base" \
    UPGRADE_WORK_ROOT="$work_root" \
    "$checked_python" "$guard" --manage shell --no-imports -c \
        'import os, sys; sys.argv = ["migration_upgrade_leaks", os.environ["UPGRADE_WORK_ROOT"]]; from ops.testing.migration_upgrade_leaks import main; raise SystemExit(main())')

# Name exactly the seeds that wrote base data, so a verdict without the AI or
# inbox history cannot pass for one that exercised it.
seeds="$(cd "$project_root" && env \
    APP_DATABASE_URL="$owner_dsn" \
    CLINIC_DATA_MODE="synthetic" \
    DJANGO_SETTINGS_MODULE="config.settings.base" \
    UPGRADE_SEED_FILE="$seed_file" \
    "$checked_python" "$guard" --manage shell --no-imports -c \
        'import json, os; print(",".join(json.load(open(os.environ["UPGRADE_SEED_FILE"]))["seeds"]))')"
printf '{"schema_version":1,"result":"PASS","base_sha":"%s","upgrade_db":"%s","seeds":"%s"}\n' \
    "$base_sha" "$upgrade_db" "$seeds" > "$work_root/verdict.json"
echo "migration-upgrade: seeds=$seeds"
echo "migration-upgrade: PASS"
