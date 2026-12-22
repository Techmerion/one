from django.db import migrations, models


class Migration(migrations.Migration):
    """The PIN is kept as Django's own password record (scrypt), which is longer than the bare digest of 0021. No
    PIN device exists anywhere before this release, so no row needs rewriting."""

    dependencies = [("accounts", "0021_pin_devices")]
    operations = [
        migrations.AlterField(
            model_name="device",
            name="passcode_hash",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
    ]
