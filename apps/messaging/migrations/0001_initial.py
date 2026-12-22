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
            name="Conversation",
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
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=["business", "id"], name="messaging_conversation_tenant_id"
                    ),
                    models.UniqueConstraint(fields=["business"], name="messaging_conversation_u0"),
                ]
            },
        ),
        migrations.CreateModel(
            name="Topic",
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
                ("name", models.CharField(max_length=120, default="", blank=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=["business", "id"], name="messaging_topic_tenant_id")
                ]
            },
        ),
        migrations.CreateModel(
            name="Message",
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
                    "conversation",
                    models.ForeignKey("messaging.Conversation", on_delete=models.PROTECT, related_name="+"),
                ),
                (
                    "sender",
                    models.ForeignKey(
                        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
                    ),
                ),
                ("direction", models.CharField(max_length=10, default="in", blank=True)),
                ("channel", models.CharField(max_length=20, default="app", blank=True)),
                ("body_enc", models.BinaryField(default=bytes, blank=True)),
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
                (
                    "topic",
                    models.ForeignKey(
                        "messaging.Topic", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
                    ),
                ),
                ("read_by_client_at", models.DateTimeField(null=True, blank=True)),
                ("read_by_office_at", models.DateTimeField(null=True, blank=True)),
                ("external_id", models.CharField(max_length=180, default="", blank=True)),
                ("client_reference", models.CharField(max_length=100, default="", blank=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=["business", "id"], name="messaging_message_tenant_id")
                ]
            },
        ),
        migrations.CreateModel(
            name="InternalNote",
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
                    "message",
                    models.ForeignKey("messaging.Message", on_delete=models.PROTECT, related_name="+"),
                ),
                (
                    "author",
                    models.ForeignKey(
                        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
                    ),
                ),
                ("body_enc", models.BinaryField(default=bytes, blank=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=["business", "id"], name="messaging_internalnote_tenant_id"
                    )
                ]
            },
        ),
        migrations.CreateModel(
            name="Task",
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
                    "message",
                    models.ForeignKey(
                        "messaging.Message", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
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
                (
                    "topic",
                    models.ForeignKey(
                        "messaging.Topic", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
                    ),
                ),
                (
                    "owner",
                    models.ForeignKey(
                        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
                    ),
                ),
                ("status", models.CharField(max_length=24, default="new", blank=True)),
                ("title", models.CharField(max_length=180, default="", blank=True)),
                ("transcript_enc", models.BinaryField(default=bytes, blank=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=["business", "id"], name="messaging_task_tenant_id")
                ]
            },
        ),
        migrations.CreateModel(
            name="DraftReply",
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
                    "message",
                    models.ForeignKey("messaging.Message", on_delete=models.PROTECT, related_name="+"),
                ),
                ("body_enc", models.BinaryField(default=bytes, blank=True)),
                ("sources", models.JSONField(default=list, blank=True)),
                ("source_snapshot", models.JSONField(default=dict, blank=True)),
                ("status", models.CharField(max_length=20, default="review", blank=True)),
                (
                    "reviewed_by",
                    models.ForeignKey(
                        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
                    ),
                ),
                ("topic", models.CharField(max_length=80, default="", blank=True)),
                ("version", models.PositiveIntegerField(default=1)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=["business", "id"], name="messaging_draftreply_tenant_id")
                ]
            },
        ),
    ]
