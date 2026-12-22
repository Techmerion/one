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
            name="ObligationRule",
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
                ("legal_source", models.CharField(max_length=500, default="", blank=True)),
                ("version", models.CharField(max_length=50, default="", blank=True)),
                ("effective_from", models.DateField()),
                ("effective_until", models.DateField(null=True, blank=True)),
                ("reminder_days", models.JSONField(default=list)),
                ("channels", models.JSONField(default=list, blank=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=["business", "id"], name="obligations_obligationrule_tenant_id"
                    )
                ]
            },
        ),
        migrations.CreateModel(
            name="Obligation",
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
                ("action_text", models.TextField(blank=True)),
                (
                    "rule",
                    models.ForeignKey(
                        "obligations.ObligationRule",
                        on_delete=models.PROTECT,
                        null=True,
                        blank=True,
                        related_name="+",
                    ),
                ),
                ("rule_version", models.CharField(max_length=50, default="", blank=True)),
                ("due_at", models.DateTimeField()),
                ("status", models.CharField(max_length=24, default="open", blank=True)),
                ("revision", models.PositiveIntegerField(default=1)),
                ("acknowledged_at", models.DateTimeField(null=True, blank=True)),
                ("submitted_at", models.DateTimeField(null=True, blank=True)),
                ("verified_at", models.DateTimeField(null=True, blank=True)),
                (
                    "verified_by",
                    models.ForeignKey(
                        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
                    ),
                ),
                ("verification_note", models.TextField(blank=True)),
                ("next_reminder_at", models.DateTimeField(null=True, blank=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=["business", "id"], name="obligations_obligation_tenant_id"
                    )
                ]
            },
        ),
        migrations.CreateModel(
            name="Request",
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
                    "obligation",
                    models.ForeignKey("obligations.Obligation", on_delete=models.PROTECT, related_name="+"),
                ),
                ("items", models.JSONField(default=list, blank=True)),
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
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=["business", "id"], name="obligations_request_tenant_id")
                ]
            },
        ),
        migrations.CreateModel(
            name="OfficeClosure",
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
                ("day", models.DateField()),
                ("reason", models.CharField(max_length=180, default="", blank=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=["business", "id"], name="obligations_officeclosure_tenant_id"
                    ),
                    models.UniqueConstraint(fields=["business", "day"], name="obligations_officeclosure_u0"),
                ]
            },
        ),
        migrations.CreateModel(
            name="CalendarItem",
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
                ("at", models.DateTimeField()),
                (
                    "obligation",
                    models.ForeignKey(
                        "obligations.Obligation",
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
                        fields=["business", "id"], name="obligations_calendaritem_tenant_id"
                    )
                ]
            },
        ),
    ]
