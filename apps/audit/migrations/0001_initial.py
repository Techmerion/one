import uuid
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True
    dependencies = [("accounts", "0001_initial"), ("businesses", "0001_initial")]
    operations = [
        migrations.CreateModel(
            name="AuditEvent",
            fields=[
                (
                    "id",
                    models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, serialize=False),
                ),
                (
                    "business",
                    models.ForeignKey("businesses.Business", on_delete=models.PROTECT, related_name="+"),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("retention_class", models.CharField(max_length=40, default="pending-policy")),
                ("retain_until", models.DateTimeField(null=True, blank=True)),
                ("legal_hold", models.BooleanField(default=False)),
                (
                    "actor",
                    models.ForeignKey(
                        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
                    ),
                ),
                ("actor_kind", models.CharField(max_length=20, default="person", blank=True)),
                ("event", models.CharField(max_length=120, default="", blank=True)),
                ("object_id", models.CharField(max_length=100, default="", blank=True)),
                ("metadata", models.JSONField(default=dict, blank=True)),
                ("previous_hash", models.CharField(max_length=64, default="", blank=True)),
                ("entry_hash", models.CharField(max_length=64, default="", blank=True)),
                ("sequence", models.PositiveBigIntegerField()),
                ("source_ip_hash", models.CharField(max_length=64, default="", blank=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=["business", "id"], name="audit_auditevent_tenant_id"),
                    models.UniqueConstraint(fields=["business", "sequence"], name="audit_auditevent_u0"),
                ]
            },
        ),
    ]
