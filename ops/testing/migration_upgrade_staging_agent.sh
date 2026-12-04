#!/usr/bin/env bash
# Lend the domain stager the rehearsal's own agent login, never the owner login.
set -euo pipefail
owner="${APP_DATABASE_URL:?}"
agent="postgresql://clinic_agent:${CLINIC_AGENT_PASSWORD:?}@${owner#*@}"
unset PGHOSTADDR
# The hosted lease has a TLS DNS identity but dials loopback. Preserve that
# pinned address outside the agent URL, whose app contract forbids overrides.
# This is the exact query prefix emitted by ci_postgres_runtime.database_url.
case "$agent" in
    *\?hostaddr=127.0.0.1\&sslmode=verify-full\&sslrootcert=?*)
        agent="${agent/\?hostaddr=127.0.0.1\&/?}"
        export PGHOSTADDR=127.0.0.1
        ;;
esac
export AGENT_DATABASE_URL="$agent"
exec "$@"
