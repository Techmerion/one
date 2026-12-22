from django.db import migrations, models


class Migration(migrations.Migration):
    """A device is only its person's key: nothing is carried over to a new one; a new device, like
    a lock, is recorded at every client of its person."""

    dependencies = [("accounts", "0017_challenge_planned_key")]
    operations = [
        migrations.RemoveField(model_name="device", name="carry_unfinished"),
        migrations.AddField(
            model_name="device",
            name="unrecorded",
            field=models.CharField(blank=True, default="", max_length=20),
        ),
        migrations.RunSQL(
            "UPDATE accounts_device SET unrecorded = 'device_locked' WHERE lock_unrecorded",
            migrations.RunSQL.noop,
        ),
        migrations.RemoveField(model_name="device", name="lock_unrecorded"),
    ]
