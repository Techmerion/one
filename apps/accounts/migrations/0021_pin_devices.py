from django.db import migrations, models
from django.utils import timezone


def lock_passkey_devices(apps, schema_editor):
    """A passkey device can no longer sign in: sign-in is the device key with its PIN. Each live one is locked, as
    «Κλείδωμα» would, so it frees its place (DEVICE_LIMIT) and shows as locked; `unrecorded` leaves the lock for the
    sweep to record at each client of its person (services.recorded_elsewhere), as after a restart."""
    Device = apps.get_model("accounts", "Device")
    Device.objects.filter(key_type="webauthn", revoked_at__isnull=True).update(
        revoked_at=timezone.now(), unrecorded="device_locked"
    )


class Migration(migrations.Migration):
    """No passkeys, on any device. The office's one-time link activates the device and the person
    chooses a six-digit PIN of One's own; five wrong ones in a row lock the device. The passkey fields stay on the old
    rows, unused; the passkey ceremonies' challenges go."""

    dependencies = [("accounts", "0020_client_made_keys")]
    operations = [
        migrations.AlterField(
            model_name="device", name="credential_id", field=models.TextField(null=True, unique=True)
        ),
        migrations.AlterField(model_name="device", name="public_key", field=models.BinaryField(null=True)),
        migrations.AddField(
            model_name="device",
            name="passcode_hash",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.AddField(
            model_name="device", name="passcode_failures", field=models.PositiveSmallIntegerField(default=0)
        ),
        migrations.RunPython(lock_passkey_devices, migrations.RunPython.noop),
        migrations.DeleteModel(name="DeviceChallenge"),
    ]
