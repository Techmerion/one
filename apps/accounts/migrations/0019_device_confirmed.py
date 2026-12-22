from django.db import migrations, models


class Migration(migrations.Migration):
    """A device's key is made with it; a link stays usable until its device is first used.
    Devices made before this were used already, or are stale: they count as used."""

    dependencies = [("accounts", "0018_drop_device_carry")]
    operations = [
        migrations.AddField(model_name="device", name="confirmed_at", field=models.DateTimeField(null=True)),
        migrations.RunSQL("UPDATE accounts_device SET confirmed_at = created_at", migrations.RunSQL.noop),
        migrations.RemoveField(model_name="devicechallenge", name="planned_device"),
        migrations.RemoveField(model_name="devicechallenge", name="planned_pin"),
        migrations.RemoveField(model_name="devicechallenge", name="planned_key"),
    ]
