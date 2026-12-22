from contextlib import contextmanager
from contextvars import ContextVar
from django.conf import settings
from core.crypto import token_digest
from core.client import client_ip

_context = ContextVar("audit_request", default={})


@contextmanager
def request_context(request, device=None, credential=None, office_key=None):
    value = {"source_hash": token_digest(settings.TOKEN_PEPPER, client_ip(request), "audit-source")}
    if device:
        value["device_id"] = str(device.id)
    if credential:
        value["service_credential_id"] = str(credential.id)
    if office_key:
        value["office_key_id"] = str(
            office_key.id
        )  # the office's assistant, through this key (core/office_api.py)
    token = _context.set(value)
    try:
        yield
    finally:
        _context.reset(token)


def metadata():
    return dict(_context.get())
