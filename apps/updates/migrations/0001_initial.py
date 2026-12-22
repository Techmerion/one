import uuid
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True
    dependencies = [("accounts", "0001_initial"), ("businesses", "0001_initial")]
    operations = [
        migrations.CreateModel(
            name="UpdateItem",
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
                ("kind", models.CharField(max_length=20, default="news", blank=True)),
                ("title", models.CharField(max_length=220, default="", blank=True)),
                ("body_enc", models.BinaryField(default=bytes, blank=True)),
                ("source_url", models.CharField(max_length=500, default="", blank=True)),
                ("source_date", models.DateField(null=True, blank=True)),
                ("kads", models.JSONField(default=list, blank=True)),
                ("sizes", models.JSONField(default=list, blank=True)),
                ("regions", models.JSONField(default=list, blank=True)),
                ("match_reason", models.TextField(blank=True)),
                ("ai_check", models.JSONField(default=dict, blank=True)),
                ("status", models.CharField(max_length=20, default="review", blank=True)),
                ("expires_at", models.DateTimeField(null=True, blank=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=["business", "id"], name="updates_updateitem_tenant_id")
                ]
            },
        ),
    ]
