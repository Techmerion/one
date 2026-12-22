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
            name="KnowledgeItem",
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
                ("title", models.CharField(max_length=180, default="", blank=True)),
                ("body_enc", models.BinaryField(default=bytes, blank=True)),
                ("approved", models.BooleanField(default=False)),
                (
                    "approved_by",
                    models.ForeignKey(
                        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
                    ),
                ),
                ("revision", models.PositiveIntegerField(default=1)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=["business", "id"], name="ai_jobs_knowledgeitem_tenant_id")
                ]
            },
        ),
        migrations.CreateModel(
            name="AutoAnswerTopic",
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
                ("name", models.CharField(max_length=100, default="", blank=True)),
                ("enabled", models.BooleanField(default=False)),
                ("rights", models.JSONField(default=list, blank=True)),
                ("clarification_questions", models.JSONField(default=list, blank=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=["business", "id"], name="ai_jobs_autoanswertopic_tenant_id"
                    ),
                    models.UniqueConstraint(fields=["business", "name"], name="ai_jobs_autoanswertopic_u0"),
                ]
            },
        ),
        migrations.CreateModel(
            name="AIJob",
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
                ("kind", models.CharField(max_length=32, default="", blank=True)),
                ("subject_kind", models.CharField(max_length=40, default="", blank=True)),
                ("subject_id", models.UUIDField()),
                (
                    "requester",
                    models.ForeignKey(
                        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
                    ),
                ),
                ("input_enc", models.BinaryField(default=bytes, blank=True)),
                ("result_enc", models.BinaryField(default=bytes, blank=True)),
                ("source_snapshot", models.JSONField(default=dict, blank=True)),
                ("status", models.CharField(max_length=24, default="queued", blank=True)),
                ("worker_id", models.CharField(max_length=64, default="", blank=True)),
                ("lease_hash", models.CharField(max_length=64, default="", blank=True)),
                ("lease_until", models.DateTimeField(null=True, blank=True)),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                ("error_code", models.CharField(max_length=80, default="", blank=True)),
                ("model", models.CharField(max_length=120, default="", blank=True)),
                ("started_at", models.DateTimeField(null=True, blank=True)),
                ("finished_at", models.DateTimeField(null=True, blank=True)),
                ("consumed_at", models.DateTimeField(null=True, blank=True)),
                (
                    "output_document",
                    models.ForeignKey(
                        "documents.Document",
                        on_delete=models.PROTECT,
                        null=True,
                        blank=True,
                        related_name="+",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=["business", "id"], name="ai_jobs_aijob_tenant_id")
                ]
            },
        ),
    ]
