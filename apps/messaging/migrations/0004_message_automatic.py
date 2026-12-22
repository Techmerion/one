from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("messaging", "0003_message_audience")]
    operations = [
        migrations.AddField(model_name="message", name="automatic", field=models.BooleanField(default=False))
    ]
