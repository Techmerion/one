#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p docs/evidence/ci
: "${PGOWNER_PASSWORD:?runtime migration-role password required}"
: "${PGPASSWORD:?runtime non-owner application password required}"
: "${PGDATABASE:?pre-provisioned test database required}"
[[ "$PGDATABASE" == test_* ]] || { echo 'Refusing non-test database'; exit 2; }
PGUSER=techmerion_owner PGPASSWORD="$PGOWNER_PASSWORD" python manage.py migrate --noinput 2>&1 | tee docs/evidence/ci/migrations.txt
PGUSER=techmerion_owner PGPASSWORD="$PGOWNER_PASSWORD" psql -v ON_ERROR_STOP=1 -f deploy/grants.sql
PGUSER=techmerion_owner PGPASSWORD="$PGOWNER_PASSWORD" python manage.py makemigrations --check --dry-run 2>&1 | tee docs/evidence/ci/migration-drift.txt
python manage.py check 2>&1 | tee docs/evidence/ci/django-check.txt
python manage.py check_security --require-scanner 2>&1 | tee docs/evidence/ci/database-role-check.txt
