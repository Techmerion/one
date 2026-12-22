"""Steps several journeys share."""

import hashlib
import json
import time
import uuid

from .content import pdf

SUBMIT = "button:not([type=button])"


def wait_ready(stack, submission_id, timeout=90):
    """Until the files worker (virus scan) and the AI worker (publication check) are done with a submission."""
    deadline = time.monotonic() + timeout
    status = None
    while time.monotonic() < deadline:
        status = stack.psql(f"SELECT status FROM publishing_submission WHERE id = '{submission_id}'")
        if status in ("ready", "exception", "published"):
            return status
        time.sleep(1)
    return status


def approve_publication(desk, client, submission_id, shot=None):
    """A person of the office presses «Δημοσίευση» on the submission's page; returns the version's id."""
    desk.goto(f"/b/{client.id}/office/publish/{submission_id}/", shot=shot)
    form = desk.page.locator(f"form[action='/b/{client.id}/office/publish/{submission_id}/approve/']")
    review = form.locator("[name=rendered_review]")
    if review.count():
        review.check()
    _status, body = desk.submit(form.locator(SUBMIT), f"/office/publish/{submission_id}/approve/")
    return body["id"]


def publish_report(
    stack, desk, client, title, period="2026-09", summary="", kind="report", category="report"
):
    """A report sent the way the office's scripts send it, checked, and published: (version id, document id)."""
    raw = pdf(f"AFM {client.afm} period {period} SYNTHETIC {uuid.uuid4().hex[:8]}")
    metadata = {
        "title": title,
        "afm": client.afm,
        "period": period,
        "kind": kind,
        "category": category,
        "source_ref": "e2e-" + uuid.uuid4().hex[:12],
        "sha256": hashlib.sha256(raw).hexdigest(),
        "idempotency_key": "e2e-" + uuid.uuid4().hex,
        "summary": summary,
    }
    submission = desk.post(
        f"/b/{client.id}/office/publish/upload/",
        {"metadata": json.dumps(metadata, ensure_ascii=False)},
        {"file": (f"{client.afm}_{period}_report.pdf", "application/pdf", raw)},
    )["id"]
    assert wait_ready(stack, submission) == "ready"
    version = approve_publication(desk, client, submission)
    document = stack.psql(f"SELECT document_id FROM publishing_submission WHERE id = '{submission}'")
    return version, document


# Every scope a key may have (apps/businesses/assistant.py SCOPES), so the journeys and probes test the whole key
# (the two six-scope lists missed requests:write and activity:read).
SCOPES = [
    "clients:read",
    "content:read",
    "numbers:write",
    "obligations:write",
    "messages:write",
    "files:write",
    "requests:write",
    "activity:read",
]


def make_key(desk, name, scopes=SCOPES, shot=None):
    """A key made on «Ρυθμίσεις γραφείου» → «Κλειδιά»; the key is read from the page's answer, never shown or saved.
    Returns (key id, key)."""
    desk.goto("/office/settings/")
    form = desk.page.locator("form[action='/office/keys/']")
    form.locator("[name=name]").fill(name)
    for box in form.locator("input[name=scopes]").all():
        box.set_checked(box.get_attribute("value") in scopes)
    if (
        "content:read" in scopes
    ):  # a key that reads the clients' content, usable from anywhere: 30 days (KEY-07)
        form.locator("select[name=days]").select_option("30")
    _status, body = desk.submit(form.locator(SUBMIT), "/office/keys/")
    secret = body["secret"]
    assert secret.startswith("tmk_")
    desk.goto("/office/settings/", shot=shot)  # reloaded: the key is no longer on the page
    key_id = body.get("id") or body.get("key_id")
    return key_id, secret


def api(key, method, path, body=None, files=None, ip="192.0.2.44"):
    """A call of the office's automation: (status, JSON or bytes, headers). Never prints the key."""
    import urllib.error
    import urllib.request
    from .stack import ORIGIN

    headers = {"Authorization": "Bearer " + key, "X-Real-IP": ip, "Accept": "application/json"}
    data = None
    if files:
        boundary = "e2e" + uuid.uuid4().hex
        parts = []
        for field, value in (body or {}).items():
            parts.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"\r\n\r\n{value}\r\n'.encode()
            )
        for field, (name, mime, raw) in files.items():
            parts.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{name}"\r\n'
                f"Content-Type: {mime}\r\n\r\n".encode()
                + raw
                + b"\r\n"
            )
        data = b"".join(parts) + f"--{boundary}--\r\n".encode()
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    elif body is not None:
        data = json.dumps(body, ensure_ascii=False).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(ORIGIN + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            raw, status, got = response.read(), response.status, dict(response.headers)
    except urllib.error.HTTPError as error:
        raw, status, got = error.read(), error.code, dict(error.headers)
    try:
        return status, json.loads(raw), got
    except ValueError:
        return status, raw, got
