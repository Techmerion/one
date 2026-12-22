import uuid
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True
    dependencies = [
        ("accounts", "0001_initial"),
        ("businesses", "0001_initial"),
        ("obligations", "0001_initial"),
    ]
    operations = [
        migrations.CreateModel(
            name="Notification",
            fields=[
                ("delivery_payload_enc", models.BinaryField(default=bytes, blank=True)),
                ("expires_at", models.DateTimeField(null=True, blank=True)),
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
                    "recipient",
                    models.ForeignKey("accounts.Person", on_delete=models.PROTECT, related_name="+"),
                ),
                ("event_key", models.CharField(max_length=220, default="", blank=True)),
                ("action_text", models.TextField(blank=True)),
                ("path", models.CharField(max_length=400, default="", blank=True)),
                ("channel", models.CharField(max_length=20, default="", blank=True)),
                ("status", models.CharField(max_length=20, default="queued", blank=True)),
                ("available_at", models.DateTimeField()),
                ("attempt_count", models.PositiveIntegerField(default=0)),
                ("lease_hash", models.CharField(max_length=64, default="", blank=True)),
                ("lease_until", models.DateTimeField(null=True, blank=True)),
                ("provider_id", models.CharField(max_length=200, default="", blank=True)),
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
                ("obligation_revision", models.PositiveIntegerField(default=0)),
                ("opened_at", models.DateTimeField(null=True, blank=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=["business", "id"], name="notifications_notification_tenant_id"
                    ),
                    models.UniqueConstraint(
                        fields=["business", "recipient", "event_key", "channel"],
                        name="notifications_notification_u0",
                    ),
                ]
            },
        ),
        migrations.CreateModel(
            name="NotificationAttempt",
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
                    "notification",
                    models.ForeignKey(
                        "notifications.Notification", on_delete=models.PROTECT, related_name="+"
                    ),
                ),
                ("number", models.PositiveIntegerField()),
                ("status", models.CharField(max_length=20, default="queued", blank=True)),
                ("provider_id", models.CharField(max_length=200, default="", blank=True)),
                ("error_code", models.CharField(max_length=80, default="", blank=True)),
                ("finished_at", models.DateTimeField(null=True, blank=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=["business", "id"], name="notifications_notificationattempt_tenant_id"
                    ),
                    models.UniqueConstraint(
                        fields=["business", "notification", "number"],
                        name="notifications_notificationattempt_u0",
                    ),
                ]
            },
        ),
        migrations.CreateModel(
            name="DeliveryReceipt",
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
                ("provider", models.CharField(max_length=30, default="", blank=True)),
                ("event_id", models.CharField(max_length=200, default="", blank=True)),
                (
                    "notification",
                    models.ForeignKey(
                        "notifications.Notification", on_delete=models.PROTECT, related_name="+"
                    ),
                ),
                ("status", models.CharField(max_length=20, default="", blank=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=["business", "id"], name="notifications_deliveryreceipt_tenant_id"
                    ),
                    models.UniqueConstraint(
                        fields=["business", "provider", "event_id"], name="notifications_deliveryreceipt_u0"
                    ),
                ]
            },
        ),
    ]
