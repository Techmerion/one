from django.db import migrations, models

# Unopened files: the client's openings of the office's files are looked up by the
# file after every change at the client (core/digest.py), so only those events are indexed, never the whole trail.


class Migration(migrations.Migration):
    dependencies = [
        ("audit", "0009_security_changes_index"),
    ]

    operations = [
        migrations.AddIndex(
            model_name="auditevent",
            index=models.Index(
                condition=models.Q(
                    (
                        "event__in",
                        ["document.view", "document.download", "publication.read", "bank_pack.downloaded"],
                    )
                ),
                fields=["business", "event", "object_id"],
                name="audit_opened_files",
            ),
        ),
    ]
