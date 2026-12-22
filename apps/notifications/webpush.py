"""Web Push, written here on `cryptography` and `httpx`: the payload encrypted to the browser's key (RFC 8291,
aes128gcm, RFC 8188) and signed for the push service (VAPID, RFC 8292). It replaces `pywebpush`, which brought eleven
packages with it (aiohttp among them) for these few lines, and followed redirects."""

import base64
import json
import os
import struct
import time
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

RECORD_SIZE = 4096
POINT = serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint


def b64url(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def unb64url(text):
    text = text.strip().replace("\n", "")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def vapid_key(private):
    """The server's key as setup.sh writes it (base64url DER), or a raw 32-byte scalar."""
    raw = unb64url(private)
    if len(raw) == 32:
        return ec.derive_private_key(int.from_bytes(raw, "big"), ec.SECP256R1())
    return serialization.load_der_private_key(raw, password=None)


def _hkdf(salt, ikm, info, length):
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(ikm)


def encrypt(payload, p256dh, auth, sender=None, salt=None):
    """One aes128gcm record for the browser's key and secret; `sender` and `salt` are fixed only by tests."""
    receiver = unb64url(p256dh)
    sender = sender or ec.generate_private_key(ec.SECP256R1())
    salt = salt or os.urandom(16)
    if len(payload) > RECORD_SIZE - 17:
        raise ValueError("push_payload_too_long")
    sent = sender.public_key().public_bytes(*POINT)
    shared = sender.exchange(
        ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), receiver)
    )
    ikm = _hkdf(unb64url(auth), shared, b"WebPush: info\0" + receiver + sent, 32)
    key = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\0", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\0", 12)
    record = AESGCM(key).encrypt(nonce, payload + b"\x02", None)  # 0x02: the last (and only) record
    return salt + struct.pack("!LB", RECORD_SIZE, len(sent)) + sent + record


def vapid_header(endpoint, key, subject, now=None):
    """`vapid t=<JWT for the push service's origin>, k=<our public key>`, good for twelve hours."""
    origin = "{0.scheme}://{0.netloc}".format(urlsplit(endpoint))
    claims = {"aud": origin, "exp": int(now or time.time()) + 12 * 3600, "sub": subject}
    signing = (
        b64url(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
        + "."
        + b64url(json.dumps(claims, separators=(",", ":")).encode())
    )
    r, s = decode_dss_signature(key.sign(signing.encode(), ec.ECDSA(hashes.SHA256())))
    token = signing + "." + b64url(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={token}, k={b64url(key.public_key().public_bytes(*POINT))}"


def push(subscription, data, ttl, timeout, private_key, subject):
    """The push service's answer; redirects are not followed (the endpoint was checked before, not where it points)."""
    keys = subscription.get("keys") or {}
    body = encrypt(data.encode(), keys.get("p256dh", ""), keys.get("auth", ""))
    return httpx.post(
        subscription["endpoint"],
        content=body,
        timeout=timeout,
        follow_redirects=False,
        headers={
            "TTL": str(ttl),
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
            "Authorization": vapid_header(subscription["endpoint"], vapid_key(private_key), subject),
        },
    )
