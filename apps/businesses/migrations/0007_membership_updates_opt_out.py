from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("businesses", "0006_businesssettings_voice_replies")]
    operations = [
        migrations.AddField(
            model_name="membership", name="updates_opt_out", field=models.BooleanField(default=False)
        )
    ]
