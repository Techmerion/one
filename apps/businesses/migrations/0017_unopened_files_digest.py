from django.db import migrations, models

# Unopened files: how many of the office's files still on the server nobody at the
# client opened, and when the first of them leaves, kept with the office's other numbers per client (core/digest.py).
# The table is under row-level security already (audit 0008); the sweep's first pass after the deploy counts them.


class Migration(migrations.Migration):
    dependencies = [
        ("businesses", "0016_officedigest_security_changes"),
    ]

    operations = [
        migrations.AddField(
            model_name="officedigest",
            name="unopened",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="officedigest",
            name="unopened_until",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
