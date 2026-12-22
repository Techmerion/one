from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0014_office_keys"),
    ]

    operations = [
        migrations.AddField(
            model_name="device",
            name="lock_unrecorded",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="devicechallenge",
            name="planned_device",
            field=models.UUIDField(null=True),
        ),
        migrations.AddField(
            model_name="devicechallenge",
            name="planned_pin",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
    ]
