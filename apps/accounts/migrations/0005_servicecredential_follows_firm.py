"""A worker credential may follow a firm: businesses it creates later are added to it at provisioning."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("accounts", "0004_invitation_replaces_devices")]

    operations = [
        migrations.AddField(
            model_name="servicecredential", name="follows_firm", field=models.UUIDField(blank=True, null=True)
        ),
    ]
