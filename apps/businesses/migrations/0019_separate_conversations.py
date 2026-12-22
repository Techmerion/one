from django.db import migrations, models


class Migration(migrations.Migration):
    """One shared conversation with the office, or one per person. Shared, as before, by default."""

    dependencies = [("businesses", "0018_drop_device_access")]
    operations = [
        migrations.AddField(
            model_name="businesssettings",
            name="separate_conversations",
            field=models.BooleanField(default=False),
        ),
    ]
