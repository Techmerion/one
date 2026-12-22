"""Replacement activations: activating one locks the person's earlier devices."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("accounts", "0003_inbound_event_routing")]

    operations = [
        migrations.AddField(
            model_name="invitation", name="replaces_devices", field=models.BooleanField(default=False)
        ),
    ]
