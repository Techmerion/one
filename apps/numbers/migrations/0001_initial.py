import uuid
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True
    dependencies = [
        ("accounts", "0001_initial"),
        ("businesses", "0001_initial"),
        ("publishing", "0001_initial"),
    ]
    operations = [
        migrations.CreateModel(
            name="Dataset",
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
                ("source", models.CharField(max_length=40, default="", blank=True)),
                ("period", models.CharField(max_length=7, default="", blank=True)),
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
                ("figures", models.JSONField(default=dict, blank=True)),
                ("published", models.BooleanField(default=False)),
                ("source_sha256", models.CharField(max_length=64, default="", blank=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=["business", "id"], name="numbers_dataset_tenant_id")
                ]
            },
        ),
    ]
