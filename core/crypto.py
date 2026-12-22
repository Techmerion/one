"""AES-GCM envelopes; adapted from v1's encryption contract, not its framework code.
Keys are runtime inputs only. Associated data binds purpose, tenant and object ID.
"""

import base64
import hashlib
import hmac
import io
import json
import secrets
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def canonical(value) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def digest(value: bytes | str) -> str:
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


def b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def b64decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


class Envelope:
    def __init__(self, keys: dict[str, str], current: str):
        if current not in keys:
            raise ValueError("Current encryption key is missing")
        self.keys = {k: b64decode(v) for k, v in keys.items()}
        if any(len(v) != 32 for v in self.keys.values()):
            raise ValueError("Data keys must be 256 bits")
        if any(not k.isascii() or not k.isalnum() or len(k) > 24 for k in keys):
            raise ValueError("Invalid key identifier")
        self.current = current

    def seal(self, data: bytes, purpose: str, business: str, object_id: str) -> bytes:
        aad = canonical([purpose, str(business), str(object_id)])
        nonce = secrets.token_bytes(12)
        head = b"TMD2:" + self.current.encode() + b":" + nonce
        # One buffer for the whole envelope, the ciphertext and its tag written straight into it: sealing a file costs
        # its size once more, not twice (head + encrypt() built the ciphertext and then copied it behind the head). The
        # bytes are the same as before; getvalue() hands the buffer over without copying it.
        out = io.BytesIO(bytes(len(head) + len(data) + 16))
        with out.getbuffer() as view:
            view[: len(head)] = head
            with view[len(head) :] as body:
                AESGCM(self.keys[self.current]).encrypt_into(nonce, data, aad, body)
        return out.getvalue()

    def open(self, data: bytes, purpose: str, business: str, object_id: str) -> bytes:
        # The same reading as split(b":", 2), with the nonce and the ciphertext taken as views: opening a file costs
        # its size once more, not three times (the split copied the payload, and the slice after the nonce copied it
        # again).
        data = bytes(data)
        first = data.index(b":")
        start = data.index(b":", first + 1) + 1
        marker, kid = data[:first], data[first + 1 : start - 1]
        if marker != b"TMD2" or kid.decode() not in self.keys or len(data) - start < 28:
            raise ValueError("Unsupported encrypted object")
        with memoryview(data) as view, view[start + 12 :] as sealed:
            return AESGCM(self.keys[kid.decode()]).decrypt(
                bytes(view[start : start + 12]), sealed, canonical([purpose, str(business), str(object_id)])
            )


def envelope_key_id(data) -> str:
    """The id of the key an envelope was sealed with, read from its header alone: no key is needed to say which key
    a stored item still depends on (core/rekey.py)."""
    parts = bytes(data[:40]).split(b":", 2)
    kid = parts[1].decode("ascii", "replace") if len(parts) == 3 else ""
    if parts[0] != b"TMD2" or not kid or not kid.isascii() or not kid.isalnum() or len(kid) > 24:
        raise ValueError("Unsupported encrypted object")
    return kid


def token_digest(secret: str, value: str, purpose: str) -> str:
    return hmac.new(secret.encode(), (purpose + "\0" + value).encode(), hashlib.sha256).hexdigest()
