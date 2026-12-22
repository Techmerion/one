from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("obligations", "0009_document_requests"),
    ]

    operations = [
        migrations.AddField(
            model_name="requestline",
            name="revision",
            field=models.PositiveIntegerField(default=0),
        ),
    ]
