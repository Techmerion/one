from django.db import migrations, models


class Migration(migrations.Migration):
    """The client's numbers by month or by quarter, as the office sets it. By month, as before."""

    dependencies = [("businesses", "0019_separate_conversations")]
    operations = [
        migrations.AddField(
            model_name="businesssettings",
            name="figures_period",
            field=models.CharField(default="month", max_length=7),
        ),
    ]
