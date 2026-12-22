from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("businesses", "0005_owner_denied_device_access"),
    ]

    operations = [
        migrations.AddField(
            model_name="businesssettings",
            name="voice_replies",
            field=models.BooleanField(default=False),
        ),
    ]
