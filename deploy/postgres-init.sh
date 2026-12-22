#!/bin/sh
set -eu
# Runs only inside the official PostgreSQL initialization process, using disposable env values.
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
    --set=owner_password="$PGOWNER_PASSWORD" --set=app_password="$PGPASSWORD" \
    --set=worker_password="$PGWORKER_PASSWORD" <<'SQL'
CREATE ROLE techmerion_owner LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE PASSWORD :'owner_password';
CREATE ROLE techmerion_app LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE PASSWORD :'app_password';
-- Background sweep: the app's privileges plus EXECUTE on service_business_directory() (deploy/grants.sql).
CREATE ROLE techmerion_worker LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE PASSWORD :'worker_password';
GRANT techmerion_app TO techmerion_worker;
CREATE DATABASE techmerion OWNER techmerion_owner;
CREATE DATABASE test_techmerion OWNER techmerion_owner;
SQL
for db in techmerion test_techmerion; do
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$db" <<'SQL'
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
ALTER SCHEMA public OWNER TO techmerion_owner;
GRANT USAGE ON SCHEMA public TO techmerion_app;
ALTER DEFAULT PRIVILEGES FOR ROLE techmerion_owner IN SCHEMA public GRANT SELECT,INSERT,UPDATE,DELETE ON TABLES TO techmerion_app;
ALTER DEFAULT PRIVILEGES FOR ROLE techmerion_owner IN SCHEMA public GRANT USAGE,SELECT ON SEQUENCES TO techmerion_app;
SQL
done
