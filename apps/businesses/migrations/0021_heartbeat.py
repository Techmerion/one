from django.db import migrations, models


class Migration(migrations.Migration):
    """When the sweep, the operations report and the backup last finished well, for the public status page
    (core/heartbeat.py). No client data: no row-level security. Its rights are in deploy/grants.sql."""

    dependencies = [("businesses", "0020_figures_period")]
    operations = [
        migrations.CreateModel(
            name="Heartbeat",
            fields=[
                ("name", models.CharField(max_length=20, primary_key=True, serialize=False)),
                ("at", models.DateTimeField()),
                ("ok", models.BooleanField(default=True)),
            ],
        ),
    ]
