"""A trace of refused sign-ins and keys: one JSON line on the `techmerion.security` logger for each refusal, written
where the code already decides to refuse (a wrong PIN or a device it locked, a wrong or missing device key, a session
without its device, a refused activation, a refused office or service key, a rate limit). An operator counts them in
the web container's output.

A line holds the event, its outcome (the refusal's own code), the route's name, the client address as the app trusts
it (core/client.py) and the ids already known there: a person's, a device's or a key's. Never a secret, a token, key
or PIN, a cookie, an email, a name, an ΑΦΜ or anything that was sent: the ids are taken only as numbers
or UUIDs, the outcome only as a short code, and nothing else of the request is read. Writing a line changes no
answer: whatever fails here is swallowed."""

import json
import logging
import re
import uuid
from django.utils import timezone

logger = logging.getLogger("techmerion.security")
CODE = re.compile(r"[a-z0-9_]{1,60}")


def security_event(request, event, outcome, **ids):
    """`ids`: person=, device=, key=; anything that is not a whole number or a UUID is left out."""
    try:
        from .client import client_ip

        match = getattr(request, "resolver_match", None)
        line = {
            "at": timezone.now().isoformat(timespec="seconds"),
            "event": event,
            "outcome": outcome if isinstance(outcome, str) and CODE.fullmatch(outcome) else "other",
            "route": getattr(match, "url_name", None) or "",
            "ip": client_ip(request) or "",
        }
        for name, value in ids.items():
            if isinstance(value, uuid.UUID) or (isinstance(value, int) and not isinstance(value, bool)):
                line[name] = str(value)
        logger.info(json.dumps(line, sort_keys=True))
    except Exception:  # a line that cannot be written is lost; the refusal goes out as it would have
        pass


def known(request, **ids):
    """Remember ids the code has just read (a device found by its id, a key by its hash), for the line a refusal
    later in this request writes."""
    request._security_ids = {**getattr(request, "_security_ids", {}), **ids}


def ids_of(request):
    return getattr(request, "_security_ids", {})
