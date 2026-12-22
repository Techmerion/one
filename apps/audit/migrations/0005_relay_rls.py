from django.db import migrations

# The relay's delivery records are tenant data: the same forced row-level security as every other scoped table.
FORWARD = """
ALTER TABLE relay_delivery ENABLE ROW LEVEL SECURITY;
ALTER TABLE relay_delivery FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_read ON relay_delivery FOR SELECT USING (business_id = NULLIF(current_setting('app.business_id', true), '')::uuid);
CREATE POLICY tenant_insert ON relay_delivery FOR INSERT WITH CHECK (business_id = NULLIF(current_setting('app.business_id', true), '')::uuid);
CREATE POLICY tenant_update ON relay_delivery FOR UPDATE USING (business_id = NULLIF(current_setting('app.business_id', true), '')::uuid) WITH CHECK (business_id = NULLIF(current_setting('app.business_id', true), '')::uuid);
CREATE POLICY tenant_delete ON relay_delivery FOR DELETE USING (business_id = NULLIF(current_setting('app.business_id', true), '')::uuid);
"""

BACKWARD = """
DROP POLICY tenant_delete ON relay_delivery;
DROP POLICY tenant_update ON relay_delivery;
DROP POLICY tenant_insert ON relay_delivery;
DROP POLICY tenant_read ON relay_delivery;
ALTER TABLE relay_delivery NO FORCE ROW LEVEL SECURITY;
ALTER TABLE relay_delivery DISABLE ROW LEVEL SECURITY;
"""


class Migration(migrations.Migration):
    dependencies = [("audit", "0004_office_alerts_and_directory"), ("relay", "0001_relay")]
    operations = [migrations.RunSQL(FORWARD, BACKWARD)]
