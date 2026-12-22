from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0015_device_key_first_and_lock_unrecorded"),
    ]

    operations = [
        migrations.AddField(
            model_name="device",
            name="carry_unfinished",
            field=models.JSONField(blank=True, null=True),
        ),
    ]
