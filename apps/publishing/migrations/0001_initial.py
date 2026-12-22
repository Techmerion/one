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
            name="Deliverable",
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
                ("title", models.CharField(max_length=220, default="", blank=True)),
                ("category", models.CharField(max_length=80, default="", blank=True)),
                ("right", models.CharField(max_length=40, default="reports", blank=True)),
                ("source_ref", models.CharField(max_length=160, default="", blank=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=["business", "id"], name="publishing_deliverable_tenant_id"
                    ),
                    models.UniqueConstraint(
                        fields=["business", "source_ref"], name="publishing_deliverable_u0"
                    ),
                ]
            },
        ),
        migrations.CreateModel(
            name="Version",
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
                    "deliverable",
                    models.ForeignKey("publishing.Deliverable", on_delete=models.PROTECT, related_name="+"),
                ),
                ("number", models.PositiveIntegerField(default=1)),
                (
                    "document",
                    models.ForeignKey("documents.Document", on_delete=models.PROTECT, related_name="+"),
                ),
                ("status", models.CharField(max_length=20, default="draft", blank=True)),
                ("period", models.CharField(max_length=7, default="", blank=True)),
                ("change_note", models.TextField(blank=True)),
                ("summary_enc", models.BinaryField(default=bytes, blank=True)),
                ("script_enc", models.BinaryField(default=bytes, blank=True)),
                (
                    "script_approved_by",
                    models.ForeignKey(
                        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
                    ),
                ),
                (
                    "publisher",
                    models.ForeignKey(
                        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
                    ),
                ),
                ("published_at", models.DateTimeField(null=True, blank=True)),
                ("checks", models.JSONField(default=dict, blank=True)),
                (
                    "audio",
                    models.ForeignKey(
                        "documents.Document",
                        on_delete=models.PROTECT,
                        null=True,
                        blank=True,
                        related_name="audio_versions",
                    ),
                ),
                (
                    "video",
                    models.ForeignKey(
                        "documents.Document",
                        on_delete=models.PROTECT,
                        null=True,
                        blank=True,
                        related_name="video_versions",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=["business", "id"], name="publishing_version_tenant_id"),
                    models.UniqueConstraint(
                        fields=["business", "deliverable", "number"], name="publishing_version_u0"
                    ),
                ]
            },
        ),
        migrations.CreateModel(
            name="Submission",
            fields=[
                ("metadata_enc", models.BinaryField(default=bytes, blank=True)),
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
                    "document",
                    models.ForeignKey("documents.Document", on_delete=models.PROTECT, related_name="+"),
                ),
                (
                    "deliverable",
                    models.ForeignKey("publishing.Deliverable", on_delete=models.PROTECT, related_name="+"),
                ),
                ("period", models.CharField(max_length=7, default="", blank=True)),
                ("expected_afm", models.CharField(max_length=9, default="", blank=True)),
                ("expected_sha256", models.CharField(max_length=64, default="", blank=True)),
                ("idempotency_key", models.CharField(max_length=180, default="", blank=True)),
                ("source", models.CharField(max_length=20, default="staff", blank=True)),
                ("auto_publish", models.BooleanField(default=False)),
                ("status", models.CharField(max_length=24, default="received", blank=True)),
                ("script_checks", models.JSONField(default=dict, blank=True)),
                ("ai_checks", models.JSONField(default=dict, blank=True)),
                ("review_note", models.TextField(blank=True)),
                (
                    "version",
                    models.ForeignKey(
                        "publishing.Version",
                        on_delete=models.PROTECT,
                        null=True,
                        blank=True,
                        related_name="+",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=["business", "id"], name="publishing_submission_tenant_id"
                    ),
                    models.UniqueConstraint(
                        fields=["business", "idempotency_key"], name="publishing_submission_u0"
                    ),
                ]
            },
        ),
    ]
