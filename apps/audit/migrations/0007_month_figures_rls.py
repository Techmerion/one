from django.db import migrations

# A client's monthly figures are tenant data: the same forced row-level security as every other scoped table.
FORWARD = """
ALTER TABLE numbers_monthfigures ENABLE ROW LEVEL SECURITY;
ALTER TABLE numbers_monthfigures FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_read ON numbers_monthfigures FOR SELECT USING (business_id = NULLIF(current_setting('app.business_id', true), '')::uuid);
CREATE POLICY tenant_insert ON numbers_monthfigures FOR INSERT WITH CHECK (business_id = NULLIF(current_setting('app.business_id', true), '')::uuid);
CREATE POLICY tenant_update ON numbers_monthfigures FOR UPDATE USING (business_id = NULLIF(current_setting('app.business_id', true), '')::uuid) WITH CHECK (business_id = NULLIF(current_setting('app.business_id', true), '')::uuid);
CREATE POLICY tenant_delete ON numbers_monthfigures FOR DELETE USING (business_id = NULLIF(current_setting('app.business_id', true), '')::uuid);
"""

BACKWARD = """
DROP POLICY tenant_delete ON numbers_monthfigures;
DROP POLICY tenant_update ON numbers_monthfigures;
DROP POLICY tenant_insert ON numbers_monthfigures;
DROP POLICY tenant_read ON numbers_monthfigures;
ALTER TABLE numbers_monthfigures NO FORCE ROW LEVEL SECURITY;
ALTER TABLE numbers_monthfigures DISABLE ROW LEVEL SECURITY;
"""


class Migration(migrations.Migration):
    dependencies = [("audit", "0006_drop_unused_fields"), ("numbers", "0004_month_figures")]
    operations = [migrations.RunSQL(FORWARD, BACKWARD)]
