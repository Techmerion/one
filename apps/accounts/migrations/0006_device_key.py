from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0005_servicecredential_follows_firm"),
    ]

    operations = [
        migrations.AddField(
            model_name="device",
            name="pin_hash",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
    ]
