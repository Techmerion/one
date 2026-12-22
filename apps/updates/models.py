from django.db import models
from core.models import TenantRecord


class UpdateItem(TenantRecord):
    kind = models.CharField(max_length=20, default="news", blank=True)
    title = models.CharField(max_length=220, default="", blank=True)
    body_enc = models.BinaryField(default=bytes, blank=True)
    source_url = models.CharField(max_length=500, default="", blank=True)
    kads = models.JSONField(default=list, blank=True)
    match_reason_enc = models.BinaryField(default=bytes, blank=True)  # it may repeat the body
    status = models.CharField(max_length=20, default="review", blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    # The form that made it (core/sending.py): keyed digests of its send code and of what it carried, so the same form
    # sent again after a lost answer is answered with this record.
    send_key = models.CharField(max_length=64, default="", blank=True)
    send_digest = models.CharField(max_length=64, default="", blank=True)

    class Meta(TenantRecord.Meta):
        constraints = TenantRecord.Meta.constraints + [
            models.UniqueConstraint(
                fields=["business", "send_key"],
                condition=~models.Q(send_key=""),
                name="updates_updateitem_send_key",
            ),
        ]
