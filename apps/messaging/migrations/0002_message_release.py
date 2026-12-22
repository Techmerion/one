from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("messaging", "0001_initial")]
    operations = [
        migrations.AddField(
            model_name="message", name="released_at", field=models.DateTimeField(null=True, blank=True)
        )
    ]
