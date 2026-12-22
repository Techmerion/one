from django.db import migrations

# The office's start page for up to 500 clients (tested at 1,000) reads each member of staff's
# own counts in one query, outside any client's space, instead of entering every client. Three narrow reads, each only
# where no client's space is entered (identity_context) and each of the person's own rows:
#   - the counts (businesses_officedigest), for the clients where the person holds an active office membership;
#   - the access rows of the person's own devices (which clients this device opens);
#   - the person's own in-app notices (how many are new at each client).
# Inside a client's space only the usual tenant policies apply. Writes stay tenant-only.
TENANT = "NULLIF(current_setting('app.business_id', true), '')::uuid"
ACTOR = "NULLIF(current_setting('app.actor_id', true), '')::bigint"
OUTSIDE = "NULLIF(current_setting('app.business_id', true), '') IS NULL"

FORWARD = f"""
ALTER TABLE businesses_officedigest ENABLE ROW LEVEL SECURITY;
ALTER TABLE businesses_officedigest FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_read ON businesses_officedigest FOR SELECT USING (business_id = {TENANT});
CREATE POLICY tenant_insert ON businesses_officedigest FOR INSERT WITH CHECK (business_id = {TENANT});
CREATE POLICY tenant_update ON businesses_officedigest FOR UPDATE USING (business_id = {TENANT}) WITH CHECK (business_id = {TENANT});
CREATE POLICY tenant_delete ON businesses_officedigest FOR DELETE USING (business_id = {TENANT});
CREATE POLICY own_read ON businesses_officedigest FOR SELECT USING (
  {OUTSIDE} AND person_id = {ACTOR}
  AND EXISTS (SELECT 1 FROM businesses_membership m
              WHERE m.business_id = businesses_officedigest.business_id AND m.person_id = businesses_officedigest.person_id
                AND m.active AND m.role IN ('staff', 'admin')));
CREATE POLICY own_device_read ON businesses_deviceaccess FOR SELECT USING (
  {OUTSIDE} AND device_id IN (SELECT d.id FROM accounts_device d WHERE d.person_id = {ACTOR}));
CREATE POLICY own_read ON notifications_notification FOR SELECT USING ({OUTSIDE} AND recipient_id = {ACTOR});
"""

BACKWARD = """
DROP POLICY own_read ON notifications_notification;
DROP POLICY own_device_read ON businesses_deviceaccess;
DROP POLICY own_read ON businesses_officedigest;
DROP POLICY tenant_delete ON businesses_officedigest;
DROP POLICY tenant_update ON businesses_officedigest;
DROP POLICY tenant_insert ON businesses_officedigest;
DROP POLICY tenant_read ON businesses_officedigest;
ALTER TABLE businesses_officedigest NO FORCE ROW LEVEL SECURITY;
ALTER TABLE businesses_officedigest DISABLE ROW LEVEL SECURITY;
"""


class Migration(migrations.Migration):
    dependencies = [("audit", "0007_month_figures_rls"), ("businesses", "0012_office_digest")]
    operations = [migrations.RunSQL(FORWARD, BACKWARD)]
