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
            name="Decision",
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
                ("proposal_enc", models.BinaryField(default=bytes, blank=True)),
                ("choice", models.TextField(blank=True)),
                ("outcome", models.TextField(blank=True)),
                (
                    "confirmed_by",
                    models.ForeignKey(
                        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
                    ),
                ),
                ("confirmed_at", models.DateTimeField(null=True, blank=True)),
                ("version", models.PositiveIntegerField(default=1)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=["business", "id"], name="decisions_decision_tenant_id")
                ]
            },
        ),
        migrations.CreateModel(
            name="Scenario",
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
                (
                    "version",
                    models.ForeignKey("publishing.Version", on_delete=models.PROTECT, related_name="+"),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=["business", "id"], name="decisions_scenario_tenant_id")
                ]
            },
        ),
    ]
