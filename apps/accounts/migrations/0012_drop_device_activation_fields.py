# The link a device was activated with records where and from which browser it was used (0010); the device's own
# copy had no reader.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0011_drop_write_only_fields"),
    ]

    operations = [
        migrations.RemoveField(
            model_name="device",
            name="activated_ip",
        ),
        migrations.RemoveField(
            model_name="device",
            name="activated_agent",
        ),
    ]
