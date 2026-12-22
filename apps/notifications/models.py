from django.db import models
from core.models import TenantRecord


class Notification(TenantRecord):
    delivery_payload_enc = models.BinaryField(default=bytes, blank=True)
    recipient = models.ForeignKey("accounts.Person", on_delete=models.PROTECT, related_name="+")
    event_key = models.CharField(max_length=220, default="", blank=True)
    action_text = models.TextField(blank=True)
    path = models.CharField(max_length=400, default="", blank=True)
    channel = models.CharField(max_length=20, default="", blank=True)
    status = models.CharField(max_length=20, default="queued", blank=True)
    available_at = models.DateTimeField()
    attempt_count = models.PositiveIntegerField(default=0)
    # Automatic attempts stop here. An office "resend" after an unknown outcome raises it; never lowers or resets.
    attempt_limit = models.PositiveIntegerField(default=5)
    # A person's "resend" starts a new logical delivery: a new idempotency key and Message-ID, so a provider never
    # deduplicates it into the earlier, possibly lost one. Attempts record their generation.
    generation = models.PositiveIntegerField(default=1)
    lease_hash = models.CharField(max_length=64, default="", blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    obligation = models.ForeignKey(
        "obligations.Obligation", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    obligation_revision = models.PositiveIntegerField(default=0)
    opened_at = models.DateTimeField(null=True, blank=True)

    class Meta(TenantRecord.Meta):
        constraints = TenantRecord.Meta.constraints + [
            models.UniqueConstraint(
                fields=["business", "recipient", "event_key", "channel"], name="notifications_notification_u0"
            ),
        ]
        # What the sweep asks of every client on every pass (services.waiting_to_send, mark_ambiguous_sends) and the
        # courier before every send: the few notices waiting or out with a courier. Notices are kept, so without
        # these each question read the client's whole history of them.
        indexes = [
            models.Index(
                fields=["business", "available_at"],
                condition=models.Q(status__in=["queued", "failed"]),
                name="notifications_waiting",
            ),
            models.Index(
                fields=["business", "lease_until"],
                condition=~models.Q(lease_hash=""),
                name="notifications_leased",
            ),
            # Unread counts by recipient across the office and within a single business.
            models.Index(
                fields=["recipient", "business"],
                condition=models.Q(channel="inapp", opened_at__isnull=True) & ~models.Q(status="cancelled"),
                name="notifications_unread_inapp",
            ),
        ]


class NotificationAttempt(TenantRecord):
    notification = models.ForeignKey("notifications.Notification", on_delete=models.PROTECT, related_name="+")
    number = models.PositiveIntegerField()
    generation = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=20, default="queued", blank=True)
    provider_id = models.CharField(max_length=200, default="", blank=True)
    error_code = models.CharField(max_length=80, default="", blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta(TenantRecord.Meta):
        constraints = TenantRecord.Meta.constraints + [
            models.UniqueConstraint(
                fields=["business", "notification", "number"], name="notifications_notificationattempt_u0"
            ),
        ]
