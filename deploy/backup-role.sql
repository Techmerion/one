-- Provision with infrastructure administration privileges; store only in the backup worker's vault.
-- Set the password interactively/via vault provisioning, not in a repository.
CREATE ROLE techmerion_backup LOGIN NOSUPERUSER BYPASSRLS NOCREATEDB NOCREATEROLE;
GRANT CONNECT ON DATABASE techmerion TO techmerion_backup;
GRANT USAGE ON SCHEMA public TO techmerion_backup;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO techmerion_backup;
GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO techmerion_backup;
ALTER DEFAULT PRIVILEGES FOR ROLE techmerion_owner IN SCHEMA public GRANT SELECT ON TABLES TO techmerion_backup;
-- Sequences are granted apart from tables: a migration's new sequence was left unreadable to the dump.
-- On a server set up before it, run this line and the GRANT ... ON ALL SEQUENCES above once, as postgres.
ALTER DEFAULT PRIVILEGES FOR ROLE techmerion_owner IN SCHEMA public GRANT SELECT ON SEQUENCES TO techmerion_backup;
-- This role can read ALL clients for backup purposes. It must never be present in app.env or the web container.
