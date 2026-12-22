"""Private model adapters. Arbitrary URLs and executable LLM tool calls are not allowed."""

import ipaddress
import os
from urllib.parse import urlsplit
from core.errors import DomainError


def local_endpoint(value):
    p = urlsplit(value)
    if p.username or p.password or p.query or p.fragment or p.path not in {"", "/"} or not p.hostname:
        raise DomainError("invalid_local_endpoint")
    # Only loopback inference endpoints. The worker lives on the DGX; no DNS-based exception.
    host = p.hostname
    try:
        allowed = ipaddress.ip_address(host).is_loopback
    except ValueError:
        allowed = host == "localhost"
    if not allowed or p.scheme not in {"http", "https"}:
        raise DomainError("local_inference_required")
    return value.rstrip("/")


def hub_endpoint(value):
    p = urlsplit(value)
    if p.username or p.password or p.query or p.fragment or p.path not in {"", "/"} or not p.hostname:
        raise DomainError("invalid_hub_origin")
    if p.scheme != "https" and not (
        os.getenv("DGX_SYNTHETIC_LOCAL") == "true" and p.hostname in {"localhost", "127.0.0.1"}
    ):
        raise DomainError("hub_tls_required")
    return value.rstrip("/")
