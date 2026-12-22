from django.db import migrations

# In 0002 the membership subquery compared m.business_id with an unqualified `id`, which PostgreSQL
# resolves to the membership's own id, so a person could never see their businesses outside a
# tenant context (the page after sign-in listed nothing). Qualify the outer column.
FIXED = """
DROP POLICY business_select ON businesses_business;
CREATE POLICY business_select ON businesses_business FOR SELECT USING (
  businesses_business.id = NULLIF(current_setting('app.business_id', true), '')::uuid
  OR EXISTS (SELECT 1 FROM businesses_membership m
             WHERE m.business_id = businesses_business.id
               AND m.person_id = NULLIF(current_setting('app.actor_id', true), '')::bigint
               AND m.active));
"""

BROKEN = """
DROP POLICY business_select ON businesses_business;
CREATE POLICY business_select ON businesses_business FOR SELECT USING (id = NULLIF(current_setting('app.business_id', true), '')::uuid OR EXISTS (SELECT 1 FROM businesses_membership m WHERE m.business_id=id AND m.person_id = NULLIF(current_setting('app.actor_id', true), '')::bigint AND m.active));
"""


class Migration(migrations.Migration):
    dependencies = [("audit", "0002_rls_and_immutability")]
    operations = [migrations.RunSQL(FIXED, BROKEN)]
