from django.db import migrations

# v2 removed django-allauth and django.contrib.sites. Their tables held a second copy of every email address;
# nothing reads them any more, so they go (data minimisation). IF EXISTS: a fresh database never had them.
SQL = """
DROP TABLE IF EXISTS account_emailconfirmation CASCADE;
DROP TABLE IF EXISTS account_emailaddress CASCADE;
DROP TABLE IF EXISTS django_site CASCADE;
DELETE FROM django_migrations WHERE app IN ('account', 'sites');
"""


class Migration(migrations.Migration):
    dependencies = [("accounts", "0007_v2_link_activation")]
    operations = [migrations.RunSQL(SQL, migrations.RunSQL.noop)]
