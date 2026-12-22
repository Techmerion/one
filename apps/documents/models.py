from django.db import models
from core.models import TenantRecord


class Document(TenantRecord):
    name = models.CharField(max_length=180, default="", blank=True)
    mime = models.CharField(max_length=120, default="", blank=True)
    kind = models.CharField(max_length=40, default="", blank=True)
    period = models.CharField(max_length=7, default="", blank=True)
    source = models.CharField(max_length=20, default="client", blank=True)
    storage_key = models.CharField(max_length=220, unique=True)
    sha256 = models.CharField(max_length=64, default="", blank=True)
    size = models.PositiveBigIntegerField(default=0)
    scan_state = models.CharField(max_length=20, default="quarantined", blank=True)
    scan_detail = models.CharField(max_length=200, default="", blank=True)
    scanned_at = models.DateTimeField(null=True, blank=True)
    office_accepted = models.BooleanField(default=False)
    accepted_by = models.ForeignKey(
        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    accepted_at = models.DateTimeField(null=True, blank=True)
    uploaded_by = models.ForeignKey(
        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    published = models.BooleanField(default=False)
    withdrawn = models.BooleanField(default=False)
    # Scripts in this file may run for clients only after a person reviewed the rendered page.
    scripts_approved = models.BooleanField(default=False)
    right = models.CharField(max_length=40, default="documents", blank=True)
    text_enc = models.BinaryField(default=bytes, blank=True)
    # When it was (last) offered (a publication restarts its 30 days on the server), when its content left the
    # server, and when its stored object was deleted (an hour later, so readers already past the gate finish).
    relay_from = models.DateTimeField(null=True, blank=True)
    purged_at = models.DateTimeField(null=True, blank=True)
    object_deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta(TenantRecord.Meta):
        # visible_documents includes purged rows and breaks creation-time ties by id.
        indexes = [
            models.Index(
                fields=["business", "-created_at", "-id"],
                condition=models.Q(withdrawn=False),
                name="documents_listed_created",
            ),
        ]
