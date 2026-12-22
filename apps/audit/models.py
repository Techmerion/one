from django.db import models
from core.models import TenantRecord


class AuditEvent(TenantRecord):
    actor = models.ForeignKey(
        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    actor_kind = models.CharField(max_length=20, default="person", blank=True)
    event = models.CharField(max_length=120, default="", blank=True)
    object_id = models.CharField(max_length=100, default="", blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    previous_hash = models.CharField(max_length=64, default="", blank=True)
    entry_hash = models.CharField(max_length=64, default="", blank=True)
    sequence = models.PositiveBigIntegerField()

    class Meta(TenantRecord.Meta):
        constraints = TenantRecord.Meta.constraints + [
            models.UniqueConstraint(fields=["business", "sequence"], name="audit_auditevent_u0"),
        ]
        # The changes to who opens a client, counted for the office's API over the last 7 days on every count of
        # its numbers (apps/notifications/security.py): a few rows among every view and send of the client. And the
        # client's openings of the office's files, found by the file without reading the whole trail
        # (apps/documents/unopened.py EVENTS), after every change at the client.
        indexes = [
            models.Index(
                fields=["business", "created_at"],
                condition=models.Q(metadata__has_key="security"),
                name="audit_security_recent",
            ),
            models.Index(
                fields=["business", "event", "object_id"],
                name="audit_opened_files",
                condition=models.Q(
                    event__in=[
                        "document.view",
                        "document.download",
                        "publication.read",
                        "bank_pack.downloaded",
                    ]
                ),
            ),
        ]
