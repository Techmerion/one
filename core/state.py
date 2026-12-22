"""Pure state rules, shared by services and acceptance tests."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from .errors import DomainError

DELIVERY_RANK = {"queued": 0, "sent": 1, "delivered": 2, "opened": 3}
CONFIRMED = {"delivered", "opened"}
DELIVERY_STATUSES = {*DELIVERY_RANK, "failed", "blocked", "unknown", "undelivered", "cancelled"}


def delivery_transition(current: str, new: str) -> str:
    """Evidence order: a confirmation (an in-app notice stored, then opened) is final against anything the
    sender concludes later (a late timeout, block or lease expiry). `undelivered` (every allowed attempt refused) waits
    for a person's resend or abandon, overridden only by a confirmation."""
    if new not in DELIVERY_STATUSES:
        raise DomainError("invalid_delivery_status")
    if current == "cancelled":
        return current
    if current in CONFIRMED:
        return new if new in DELIVERY_RANK and DELIVERY_RANK[new] > DELIVERY_RANK[current] else current
    if current == "undelivered":
        return new if new in CONFIRMED else current
    if new in DELIVERY_RANK and current in DELIVERY_RANK:
        return new if DELIVERY_RANK[new] > DELIVERY_RANK[current] else current
    return new


def next_allowed(now: datetime, start: int, end: int, timezone: str = "Europe/Athens") -> datetime:
    if now.tzinfo is None or not (0 <= start <= 23 and 0 <= end <= 23):
        raise DomainError("invalid_quiet_hours")
    if start == end:
        return now
    local = now.astimezone(ZoneInfo(timezone))
    quiet = (start <= local.hour < end) if start < end else (local.hour >= start or local.hour < end)
    if not quiet:
        return now
    target = local.replace(hour=end, minute=0, second=0, microsecond=0)
    if target <= local:
        target += timedelta(days=1)
    return target.astimezone(now.tzinfo)


def obligation_action(status: str, action: str, staff: bool) -> str:
    if status == "cancelled":  # made by mistake and withdrawn: final, a correct one is made anew
        raise DomainError("invalid_obligation_action", status=409)
    if action == "acknowledge" and status != "complete":
        return status  # A receipt is NOT completion.
    if action == "submit" and status in {"open", "received", "proof"}:
        return "received"
    if action == "complete" and staff and status != "complete":  # finished once: a reopen comes first
        return "complete"
    if action == "proof" and staff and status == "received":
        # The evidence of a payment the client said was made: «Πλήρωσα» stands, and nothing asks to pay again. That
        # is "reopen", a separate and deliberate act.
        return "proof"
    if action == "reopen" and staff:
        return "open"
    if action == "cancel" and staff and status != "complete":
        return "cancelled"
    raise DomainError("invalid_obligation_action", status=409)
