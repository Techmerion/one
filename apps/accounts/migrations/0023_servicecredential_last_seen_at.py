from django.db import migrations, models


class Migration(migrations.Migration):
    """Last authenticated poll of a service credential, throttled in core/views.py so ops_report can distinguish
    an idle worker from an unreachable one."""

    dependencies = [("accounts", "0022_pin_record")]
    operations = [
        migrations.AddField(
            model_name="servicecredential",
            name="last_seen_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
