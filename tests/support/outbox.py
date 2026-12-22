"""The courier's side of notices: delivery through a stand-in provider, and what each person's notices became."""

from core.tenancy import tenant_context
from apps.notifications.channels import DeliveryResult
from apps.notifications.models import Notification
from apps.notifications.services import deliver_one


class Courier:
    """Stands in for the providers: keeps what would have left and accepts it."""

    def __init__(self):
        self.sent = []

    def __call__(self, channel, destination, text, path, notification_id):
        self.sent.append((channel, destination, path))
        return DeliveryResult("delivered" if channel == "inapp" else "sent", "synthetic-" + notification_id)


def deliver(cast, real=False):
    """Everything due in business A, as the courier task does it, through the stand-in or (`real`) the app's own
    adapters, whose mail stays in Django's test outbox."""
    courier = Courier()
    while deliver_one(cast.A.id, provider=None if real else courier):
        pass
    return courier


def notices(cast, who, prefix=""):
    """The statuses of `who`'s notices whose event key starts with `prefix`."""
    with tenant_context(cast.A.id):
        return set(
            Notification.objects.filter(recipient=cast.people[who], event_key__startswith=prefix).values_list(
                "status", flat=True
            )
        )
