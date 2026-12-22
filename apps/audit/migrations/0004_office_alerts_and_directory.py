from django.db import migrations

# OfficeAlert is tenant data: same forced row-level security as every other scoped table.
# The service directory lets background workers (sweep) list business ids and their active flag WITHOUT a tenant
# context, and nothing else: no names, no AFM, no tenant content. It runs as the table owner (SECURITY DEFINER);
# EXECUTE is granted only to the separate worker role in deploy/grants.sql, never to the web application role.
FORWARD = """
ALTER TABLE businesses_officealert ENABLE ROW LEVEL SECURITY;
ALTER TABLE businesses_officealert FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_read ON businesses_officealert FOR SELECT USING (business_id = NULLIF(current_setting('app.business_id', true), '')::uuid);
CREATE POLICY tenant_insert ON businesses_officealert FOR INSERT WITH CHECK (business_id = NULLIF(current_setting('app.business_id', true), '')::uuid);
CREATE POLICY tenant_update ON businesses_officealert FOR UPDATE USING (business_id = NULLIF(current_setting('app.business_id', true), '')::uuid) WITH CHECK (business_id = NULLIF(current_setting('app.business_id', true), '')::uuid);
CREATE POLICY tenant_delete ON businesses_officealert FOR DELETE USING (business_id = NULLIF(current_setting('app.business_id', true), '')::uuid);
CREATE POLICY directory_owner ON businesses_business FOR SELECT TO CURRENT_USER USING (true);
CREATE FUNCTION service_business_directory() RETURNS TABLE(id uuid, active boolean)
  LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
  AS $$ SELECT b.id, b.active FROM businesses_business b ORDER BY b.id $$;
REVOKE ALL ON FUNCTION service_business_directory() FROM PUBLIC;
"""

BACKWARD = """
DROP FUNCTION service_business_directory();
DROP POLICY directory_owner ON businesses_business;
DROP POLICY tenant_delete ON businesses_officealert;
DROP POLICY tenant_update ON businesses_officealert;
DROP POLICY tenant_insert ON businesses_officealert;
DROP POLICY tenant_read ON businesses_officealert;
ALTER TABLE businesses_officealert NO FORCE ROW LEVEL SECURITY;
ALTER TABLE businesses_officealert DISABLE ROW LEVEL SECURITY;
"""


class Migration(migrations.Migration):
    dependencies = [("audit", "0003_fix_business_select_policy"), ("businesses", "0003_office_identity")]
    operations = [migrations.RunSQL(FORWARD, BACKWARD)]
