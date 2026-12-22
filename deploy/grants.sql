-- Run as the table-owner migration role, NOT the web application role.
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO techmerion_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO techmerion_app;
REVOKE TRUNCATE ON ALL TABLES IN SCHEMA public FROM techmerion_app;
REVOKE UPDATE, DELETE ON audit_auditevent FROM techmerion_app;
REVOKE ALL ON django_migrations FROM techmerion_app;
REVOKE UPDATE, DELETE ON businesses_firmevent FROM techmerion_app;
-- The status page's heartbeats (core/heartbeat.py): no client data, so no row policy. The web role only reads them;
-- the worker role (sweep, ops_report, `heartbeat backup`) writes them, so no request can mark the server well.
REVOKE INSERT, UPDATE, DELETE ON businesses_heartbeat FROM techmerion_app;
GRANT INSERT, UPDATE ON businesses_heartbeat TO techmerion_worker;
-- Background workers (sweep) connect as techmerion_worker: a member of techmerion_app (same table rights, same
-- forced RLS) that may additionally list business ids through the service directory. The web role may not.
REVOKE ALL ON FUNCTION service_business_directory() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION service_business_directory() TO techmerion_worker;
-- RLS policies remain enabled and forced. No role membership lets techmerion_app SET ROLE to owner.
