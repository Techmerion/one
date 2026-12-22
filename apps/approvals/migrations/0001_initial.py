import uuid
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True
    dependencies = [
        ("accounts", "0001_initial"),
        ("businesses", "0001_initial"),
        ("documents", "0001_initial"),
    ]
    operations = [
        migrations.CreateModel(
            name="Approval",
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
                ("kind", models.CharField(max_length=20, default="office_prepared", blank=True)),
                ("title", models.CharField(max_length=220, default="", blank=True)),
                ("description_enc", models.BinaryField(default=bytes, blank=True)),
                (
                    "requested_by",
                    models.ForeignKey("accounts.Person", on_delete=models.PROTECT, related_name="+"),
                ),
                (
                    "approver",
                    models.ForeignKey(
                        "accounts.Person", on_delete=models.PROTECT, related_name="approvals_to_decide"
                    ),
                ),
                (
                    "document",
                    models.ForeignKey(
                        "documents.Document",
                        on_delete=models.PROTECT,
                        null=True,
                        blank=True,
                        related_name="+",
                    ),
                ),
                ("decision", models.CharField(max_length=20, default="pending", blank=True)),
                ("decided_at", models.DateTimeField(null=True, blank=True)),
                ("comment", models.TextField(blank=True)),
                ("version", models.PositiveIntegerField(default=1)),
                ("next_reminder_at", models.DateTimeField(null=True, blank=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=["business", "id"], name="approvals_approval_tenant_id")
                ]
            },
        ),
    ]
