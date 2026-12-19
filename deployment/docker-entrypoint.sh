#!/bin/sh
# Seeds the database (idempotent) before the web server starts.
# SEED_ON_START=false skips it, e.g. for a database that is already filled.
set -e
if [ "${SEED_ON_START:-true}" = "true" ]; then
    python deployment/seed.py
fi
exec "$@"
