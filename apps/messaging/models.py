from django.db import models
from core.models import TenantRecord


class Conversation(TenantRecord):
    pass

    class Meta(TenantRecord.Meta):
        constraints = TenantRecord.Meta.constraints + [
            models.UniqueConstraint(fields=["business"], name="messaging_conversation_u0"),
        ]


class Message(TenantRecord):
    conversation = models.ForeignKey("messaging.Conversation", on_delete=models.PROTECT, related_name="+")
    sender = models.ForeignKey(
        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    direction = models.CharField(max_length=10, default="in", blank=True)
    channel = models.CharField(max_length=20, default="app", blank=True)
    body_enc = models.BinaryField(default=bytes, blank=True)
    document = models.ForeignKey(
        "documents.Document", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    audience_rights = models.JSONField(default=list, blank=True)
    audience_person = models.ForeignKey(
        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    reply_to = models.ForeignKey(
        "messaging.Message", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    released_at = models.DateTimeField(null=True, blank=True)
    read_by_client_at = models.DateTimeField(null=True, blank=True)
    read_by_office_at = models.DateTimeField(null=True, blank=True)
    client_reference = models.CharField(max_length=100, default="", blank=True)
    automatic = models.BooleanField(
        default=False
    )  # written by AI without a person reading it first (AI Act art. 50)
    # Set when its text left the server: 30 days after it was offered, once the office archive holds it (apps/relay).
    purged_at = models.DateTimeField(null=True, blank=True)
    # SHA-256 of what was asked (text, attachment, reply, audience): a retry is compared with this, never with the
    # stored text, which is gone after the purge.
    request_digest = models.CharField(max_length=64, default="", blank=True)

    class Meta(TenantRecord.Meta):
        # The conversation as it is read and polled: one business, newest first.
        indexes = [models.Index(fields=["business", "created_at", "id"], name="messaging_message_chrono")]


class InternalNote(TenantRecord):
    message = models.ForeignKey("messaging.Message", on_delete=models.PROTECT, related_name="+")
    author = models.ForeignKey(
        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    body_enc = models.BinaryField(default=bytes, blank=True)
    purged_at = models.DateTimeField(null=True, blank=True)


class Task(TenantRecord):
    message = models.ForeignKey(
        "messaging.Message", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    document = models.ForeignKey(
        "documents.Document", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    owner = models.ForeignKey(
        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    status = models.CharField(max_length=24, default="new", blank=True)
    title = models.CharField(max_length=180, default="", blank=True)


class DraftReply(TenantRecord):
    message = models.ForeignKey("messaging.Message", on_delete=models.PROTECT, related_name="+")
    body_enc = models.BinaryField(default=bytes, blank=True)
    source_snapshot = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=20, default="review", blank=True)
    topic = models.CharField(max_length=80, default="", blank=True)
    version = models.PositiveIntegerField(default=1)
