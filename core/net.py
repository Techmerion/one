"""Outbound destinations are server-configured; never follow arbitrary client URLs."""

from urllib.parse import urlsplit


def trusted_push_endpoint(url: str) -> bool:
    p = urlsplit(url)
    host = p.hostname or ""
    allowed = (
        host in {"fcm.googleapis.com", "updates.push.services.mozilla.com", "web.push.apple.com"}
        or host.endswith(".push.apple.com")
        or host.endswith(".notify.windows.com")
    )  # Edge on Windows (WNS)
    return bool(
        p.scheme == "https"
        and allowed
        and not p.username
        and not p.password
        and p.port in (None, 443)
        and not p.fragment
    )
