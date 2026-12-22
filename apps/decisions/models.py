from django.db import models
from core.models import TenantRecord


class Decision(TenantRecord):
    title = models.CharField(max_length=220, default="", blank=True)
    proposal_enc = models.BinaryField(default=bytes, blank=True)
    confirmed_by = models.ForeignKey(
        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    confirmed_at = models.DateTimeField(null=True, blank=True)
    version = models.PositiveIntegerField(default=1)
    # The form that made it (core/sending.py): keyed digests of its send code and of what it carried, so the same form
    # sent again after a lost answer is answered with this record.
    send_key = models.CharField(max_length=64, default="", blank=True)
    send_digest = models.CharField(max_length=64, default="", blank=True)

    class Meta(TenantRecord.Meta):
        constraints = TenantRecord.Meta.constraints + [
            models.UniqueConstraint(
                fields=["business", "send_key"],
                condition=~models.Q(send_key=""),
                name="decisions_decision_send_key",
            ),
        ]
