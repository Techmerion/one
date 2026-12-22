# The bank packs saved by the office went with their routes: the bank folder's ZIP takes the files
# chosen on the page. Dropping each table drops its row-level policies with it.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("audit", "0002_rls_and_immutability"),
        ("documents", "0005_quarantined_by_default"),
    ]

    operations = [
        migrations.DeleteModel(name="BankPackItem"),
        migrations.DeleteModel(name="BankPack"),
    ]
