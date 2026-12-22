import json
from functools import lru_cache
from django.conf import settings
from .crypto import Envelope


@lru_cache(maxsize=1)
def crypto():
    return Envelope(json.loads(settings.DATA_KEYS_JSON), settings.DATA_CURRENT_KEY)


def encrypt_text(text, purpose, business, object_id):
    return crypto().seal(str(text).encode(), purpose, str(business), str(object_id))


def decrypt_text(value, purpose, business, object_id):
    return crypto().open(bytes(value), purpose, str(business), str(object_id)).decode() if value else ""
