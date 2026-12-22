"""Who is on the other end of a request, as far as we can trust it.

In production the app is only reachable through the nginx edge container. The edge resolves the real
client address and sends it as X-Real-IP, and says which listener the request came
through in X-Techmerion-Listener ("public" on 443, "private" on the VPN-only 8443). Those headers are
believed only when the TCP peer is one of TRUSTED_PROXY_NETWORKS; anything else is a direct client.
"""

import ipaddress
from django.conf import settings


def _ip(value):
    try:
        return ipaddress.ip_address((value or "").strip())
    except ValueError:
        return None


def _within(addr, networks):
    return addr is not None and any(
        addr in ipaddress.ip_network(n.strip(), strict=False) for n in networks if n.strip()
    )


def via_trusted_proxy(request):
    return _within(_ip(request.META.get("REMOTE_ADDR")), settings.TRUSTED_PROXY_NETWORKS)


def client_ip(request):
    """The client address for rate limits and audit; falls back to the TCP peer."""
    if via_trusted_proxy(request):
        forwarded = _ip(request.META.get("HTTP_X_REAL_IP"))
        if forwarded is not None:
            return str(forwarded)
    return request.META.get("REMOTE_ADDR", "")


def from_private_network(request):
    """True only for the DGX worker path: a VPN client address that came through the private listener
    (or, with no proxy in between, straight from an allowed network such as loopback in development)."""
    if via_trusted_proxy(request):
        if request.META.get("HTTP_X_TECHMERION_LISTENER") != "private":
            return False
    return _within(_ip(client_ip(request)), settings.PRIVATE_WORKER_NETWORKS)
