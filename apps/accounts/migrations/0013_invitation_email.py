# The invitation email: when it went and what the mail server said, for the office's pages.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0012_drop_device_activation_fields"),
    ]

    operations = [
        migrations.AddField(
            model_name="invitation",
            name="emailed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="invitation",
            name="email_status",
            field=models.CharField(blank=True, default="", max_length=12),
        ),
    ]
