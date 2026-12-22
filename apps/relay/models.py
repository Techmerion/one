from django.db import models
from django.db.models import Q
from core.models import TenantRecord


class Delivery(TenantRecord):
    """One acknowledgement: the office archive (no device) stored this envelope of this item. Only an acknowledgement
    of the item's current envelope counts. Devices write none:
    nothing is pushed to them, people download what they ask for."""

    kind = models.CharField(max_length=10)  # message | note | file
    item_id = models.UUIDField()
    device = models.ForeignKey(
        "accounts.Device", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    sha256 = models.CharField(max_length=64)
    delivered_at = models.DateTimeField()

    class Meta(TenantRecord.Meta):
        constraints = TenantRecord.Meta.constraints + [
            models.UniqueConstraint(
                fields=["business", "kind", "item_id", "device"], name="relay_delivery_device"
            ),
            models.UniqueConstraint(
                fields=["business", "kind", "item_id"],
                condition=Q(device__isnull=True),
                name="relay_delivery_archive",
            ),
        ]
