from django.db import migrations, models


class Migration(migrations.Migration):
    """A link a client's owner gave, and the device made with it: such a key
    never opens a second client; the office's link does. Links and devices made before this count as the office's:
    no real client data exists before the first release."""

    dependencies = [("accounts", "0019_device_confirmed")]
    operations = [
        migrations.AddField(
            model_name="invitation", name="client_issued", field=models.BooleanField(default=False)
        ),
        migrations.AddField(
            model_name="device", name="client_made", field=models.BooleanField(default=False)
        ),
    ]
