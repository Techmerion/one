import uuid
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True
    dependencies = [("accounts", "0001_initial"), ("businesses", "0001_initial")]
    operations = [
        migrations.CreateModel(
            name="Document",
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
                ("name", models.CharField(max_length=180, default="", blank=True)),
                ("mime", models.CharField(max_length=120, default="", blank=True)),
                ("kind", models.CharField(max_length=40, default="", blank=True)),
                ("period", models.CharField(max_length=7, default="", blank=True)),
                ("source", models.CharField(max_length=20, default="client", blank=True)),
                ("storage_key", models.CharField(max_length=220, unique=True)),
                ("sha256", models.CharField(max_length=64, default="", blank=True)),
                ("size", models.PositiveBigIntegerField(default=0)),
                ("scan_state", models.CharField(max_length=20, default="received", blank=True)),
                ("scan_detail", models.CharField(max_length=200, default="", blank=True)),
                ("scanned_at", models.DateTimeField(null=True, blank=True)),
                ("office_accepted", models.BooleanField(default=False)),
                (
                    "accepted_by",
                    models.ForeignKey(
                        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
                    ),
                ),
                ("accepted_at", models.DateTimeField(null=True, blank=True)),
                (
                    "uploaded_by",
                    models.ForeignKey(
                        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
                    ),
                ),
                ("published", models.BooleanField(default=False)),
                ("withdrawn", models.BooleanField(default=False)),
                ("right", models.CharField(max_length=40, default="documents", blank=True)),
                ("text_enc", models.BinaryField(default=bytes, blank=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=["business", "id"], name="documents_document_tenant_id")
                ]
            },
        ),
        migrations.CreateModel(
            name="BankPack",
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
                ("name", models.CharField(max_length=180, default="", blank=True)),
                ("ready", models.BooleanField(default=False)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=["business", "id"], name="documents_bankpack_tenant_id")
                ]
            },
        ),
        migrations.CreateModel(
            name="BankPackItem",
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
                ("pack", models.ForeignKey("documents.BankPack", on_delete=models.PROTECT, related_name="+")),
                (
                    "document",
                    models.ForeignKey("documents.Document", on_delete=models.PROTECT, related_name="+"),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=["business", "id"], name="documents_bankpackitem_tenant_id"
                    ),
                    models.UniqueConstraint(
                        fields=["business", "pack", "document"], name="documents_bankpackitem_u0"
                    ),
                ]
            },
        ),
    ]
