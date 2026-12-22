from django.db import migrations


class Migration(migrations.Migration):
    """A device opens what its person may open: no access row per business. Its row-level
    policies (audit 0002, 0008) go with the table."""

    dependencies = [("businesses", "0017_unopened_files_digest"), ("audit", "0010_unopened_files_index")]
    operations = [migrations.DeleteModel(name="DeviceAccess")]
