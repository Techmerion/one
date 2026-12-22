from django.db import migrations


class Migration(migrations.Migration):
    """A recording's transcript is kept once, on the recording. Every transcript was written to both."""

    dependencies = [
        ("messaging", "0009_drop_write_only_fields"),
    ]

    operations = [
        migrations.RemoveField(
            model_name="task",
            name="transcript_enc",
        ),
    ]
