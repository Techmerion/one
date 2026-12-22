from django.db import models
from core.models import TenantRecord


class Approval(TenantRecord):
    kind = models.CharField(max_length=20, default="office_prepared", blank=True)
    title = models.CharField(max_length=220, default="", blank=True)
    description_enc = models.BinaryField(default=bytes, blank=True)
    requested_by = models.ForeignKey("accounts.Person", on_delete=models.PROTECT, related_name="+")
    approver = models.ForeignKey(
        "accounts.Person", on_delete=models.PROTECT, related_name="approvals_to_decide"
    )
    document = models.ForeignKey(
        "documents.Document", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    decision = models.CharField(max_length=20, default="pending", blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    comment_enc = models.BinaryField(default=bytes, blank=True)
    version = models.PositiveIntegerField(default=1)
    next_reminder_at = models.DateTimeField(null=True, blank=True)
    # A filing authorisation: one "Συμφωνώ" for one filing to one authority for one period. The
    # exact words shown are kept (encrypted) with their SHA-256; the decision must name that digest.
    authority = models.CharField(max_length=20, default="", blank=True)
    period = models.CharField(max_length=7, default="", blank=True)
    authorisation_enc = models.BinaryField(default=bytes, blank=True)
    authorisation_digest = models.CharField(max_length=64, default="", blank=True)
    # The report version the approver was shown, when the file asked about is a report:
    # an approval is of that version and no other, and `version` above stays the approval's own counter.
    report = models.ForeignKey(
        "publishing.Version", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    # The form that made it (core/sending.py): keyed digests of its send code and of what it carried, so the same form
    # sent again after a lost answer is answered with this record.
    send_key = models.CharField(max_length=64, default="", blank=True)
    send_digest = models.CharField(max_length=64, default="", blank=True)

    class Meta(TenantRecord.Meta):
        constraints = TenantRecord.Meta.constraints + [
            models.UniqueConstraint(
                fields=["business", "send_key"],
                condition=~models.Q(send_key=""),
                name="approvals_approval_send_key",
            ),
        ]
