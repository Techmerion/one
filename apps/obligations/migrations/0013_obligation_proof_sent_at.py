from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("obligations", "0012_request_rounds"),
    ]

    operations = [
        migrations.AddField(
            model_name="obligation",
            name="proof_sent_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
