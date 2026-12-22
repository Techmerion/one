"""Area 2: input abuse. CSRF, uploads (sizes, types, names, containers, HTML, SVG), huge and malformed fields,
duplicate parameters, odd numbers, RF codes and dates. Every refusal must be a 4xx with a reason, never a 500, and
nothing refused may be stored.

    python tools/probes/probe_input.py
"""

import io
import json
import sys
import time
import uuid
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
from common import BASE, Probe, short, rf_code  # noqa: E402

P = Probe("2 input abuse")
PDF = b"%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF\n"
MB = 1024 * 1024


def refused(name, r, codes=(400, 403, 409, 413, 415, 422)):
    return P.check(name, r.status_code in codes, short(r))


def doc_count(bid):
    return int(common.psql(f"select count(*) from documents_document where business_id='{bid}'"))


def wait_scanned(doc_id, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        state = common.psql(f"select scan_state from documents_document where id='{doc_id}'")
        if state and state != "quarantined":
            return state
        time.sleep(0.5)
    return "quarantined"


def docx(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in entries.items():
            z.writestr(name, data)
    return buf.getvalue()


def main():
    w = common.load_world()
    A = w["clients"]["A"]
    bid = A["id"]
    owner = common.client(w, "ownerA")
    admin = common.client(w, "admin")
    upload = f"/b/{bid}/documents/upload/"
    send = f"/b/{bid}/messages/send/"

    # ---- CSRF
    r = owner.post(send, data={"body": "x"}, csrf=False)
    P.check("CSRF: no token refused 403", r.status_code == 403, short(r))
    r = owner.post(send, data={"body": "x"}, headers={"X-CSRFToken": "A" * 64})
    P.check("CSRF: forged token refused 403", r.status_code == 403, short(r))
    r = owner.post(send, data={"body": "x"}, headers={"Origin": "https://evil.example"})
    P.check("CSRF: valid token from a foreign Origin refused 403", r.status_code == 403, short(r))
    r = owner.post(send, data={"body": "x"}, headers={"Origin": "null"})
    P.check("CSRF: Origin null refused 403", r.status_code == 403, short(r))
    r = owner.post("/office/keys/", data={"name": "x", "scopes": "clients:read"}, csrf=False)
    P.check("CSRF: office key creation without token refused", r.status_code == 403, short(r))
    r = admin.get(f"/b/{bid}/notifications/read-all/")
    P.check("GET on a POST-only route changes nothing (405)", r.status_code == 405, short(r))
    r = owner.post("/auth/logout/", csrf=False)
    P.check("CSRF: logout without token refused", r.status_code == 403, short(r))

    # ---- uploads: sizes
    before = doc_count(bid)
    r = owner.post(upload, files={"file": ("empty.pdf", b"", "application/pdf")})
    refused("upload: 0-byte file refused", r)
    big = PDF + b"0" * (64 * MB + 1 - len(PDF))
    t = time.time()
    r = owner.post(upload, files={"file": ("big.pdf", big, "application/pdf")})
    refused(f"upload: 64 MiB + 1 byte refused ({time.time() - t:.1f}s)", r)
    big = PDF + b"0" * (100 * MB)
    r = owner.post(upload, files={"file": ("bigger.pdf", big, "application/pdf")})
    refused("upload: 100 MiB refused", r)
    del big
    r = owner.post(upload, files=[("file", (f"p{i}.pdf", PDF, "application/pdf")) for i in range(11)])
    refused("upload: 11 files at once refused (max 10)", r)
    r = owner.post(upload, files={"other": ("x.pdf", PDF, "application/pdf")})
    refused("upload: unexpected file field refused", r)
    P.check(
        "upload: nothing stored for the refused sizes/fields",
        doc_count(bid) == before,
        f"{before} -> {doc_count(bid)}",
    )

    # ---- uploads: types
    exe = b"MZ\x90\x00" + b"\x00" * 200
    for name, data, label in [
        ("report.exe", PDF, "PDF named .exe"),
        ("invoice.pdf", exe, "EXE named .pdf"),
        ("photo.png", PDF, "PDF named .png"),
        ("data.csv", b"a,b\n\xff\xfe\n", "invalid UTF-8 CSV"),
        ("data.txt", b"a\x00b", "NUL in text"),
        (
            "logo.svg",
            b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
            "SVG with script",
        ),
        ("archive.zip", docx({"a.txt": "x"}), "ZIP"),
        ("noext", PDF, "no extension"),
        ("x.docx", docx({"word/other.xml": "x"}), "docx without document.xml"),
    ]:
        r = owner.post(upload, files={"file": (name, data, "application/octet-stream")})
        refused(f"upload: {label} refused", r)
    bomb = docx({"word/document.xml": b"<w/>" + b"\0" * (60 * MB)})
    r = owner.post(
        upload,
        files={
            "file": (
                "bomb.docx",
                bomb,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
    )
    refused(f"upload: zip bomb docx ({len(bomb) // 1024} KiB -> 60 MiB) refused", r)
    inner = docx({"word/document.xml": b"<w/>" + b"\0" * (30 * MB)})
    nested = docx({"word/document.xml": "<w:document/>", "word/embeddings/inner.docx": inner})
    r = owner.post(upload, files={"file": ("nested.docx", nested, "application/octet-stream")})
    P.check(
        "upload: nested bomb inside a docx refused or harmless",
        r.status_code in (201, 400, 409, 413),
        short(r),
    )
    if r.status_code == 201:
        state = wait_scanned(r.json()["id"])
        P.info(
            "nested docx accepted",
            f"scan {state}; the inner archive is not opened by intake (it is scanned only)",
        )
    P.check(
        "upload: nothing stored for refused types",
        doc_count(bid) - before <= (1 if r.status_code == 201 else 0),
        f"{before} -> {doc_count(bid)}",
    )

    # ---- uploads: names
    names = {
        "dotdot": "../../../etc/passwd.pdf",
        "nul": "a\x00b.pdf",
        "rtl": "invoice\u202efdp.exe.pdf",
        "greek300": "Α" * 300 + ".pdf",
        "emoji": "τιμολόγιο 🧾💶.pdf",
        "windows": "C:\\Windows\\system32\\x.pdf",
        "newline": "a\r\nContent-Type: text/html\r\n.pdf",
        "quote": 'a";filename=evil.html; .pdf',
        "markup": "<img src=x onerror=alert(7)>.pdf",
    }
    for label, name in names.items():
        r = owner.post(upload, files={"file": (name, PDF, "application/pdf")})
        if not P.check(f"name {label}: accepted or refused cleanly", r.status_code in (201, 400), short(r)):
            continue
        if r.status_code != 201:
            continue
        did = r.json()["id"]
        stored = common.psql(f"select name from documents_document where id='{did}'")
        bad = any(ch in stored for ch in ("/", "\\", "\x00", "\u202e", "\r", "\n")) or len(stored) > 160
        P.check(f"name {label}: stored name clean ({len(stored)} chars)", not bad, repr(stored[:60]))
        if wait_scanned(did) == "clean":
            d = owner.get(f"/b/{bid}/documents/{did}/download/")
            cd = d.headers.get("Content-Disposition", "")
            P.check(
                f"name {label}: download header safe",
                d.status_code == 200
                and "\r" not in cd
                and "\n" not in cd
                and cd.startswith("attachment; filename*=UTF-8''")
                and '"' not in cd.split("''", 1)[-1],
                f"{d.status_code} {cd[:80]}",
            )
    page = owner.get(f"/b/{bid}/documents/?from=you", headers={"Accept": "text/html"})
    P.check("documents page renders with the odd names (no 500)", page.status_code == 200, short(page))
    # The check named markup and looked for the direction override alone.
    P.check(
        "documents page escapes names (no raw <, no RLO)",
        "\u202e" not in page.text and "<img src=x onerror=alert(7)>" not in page.text,
        "raw name in page",
    )

    # ---- HTML upload: sandbox only, never downloadable
    html = b"<!doctype html><html><body><h1>x</h1><script>document.title='pwned'</script></body></html>"
    r = owner.post(upload, files={"file": ("page.html", html, "text/html")})
    if P.check("client HTML upload accepted for the sandbox", r.status_code == 201, short(r)):
        did = r.json()["id"]
        P.check("client HTML scanned clean", wait_scanned(did) == "clean")
        for who in ("ownerA", "admin"):
            c = common.client(w, who)
            v = c.get(
                f"/b/{bid}/documents/{did}/view/",
                headers={"Sec-Fetch-Dest": "iframe", "Sec-Fetch-Site": "same-origin"},
            )
            csp = v.headers.get("Content-Security-Policy", "")
            P.check(
                f"HTML view as {who}: sandboxed, scripts off",
                v.status_code == 200 and csp.startswith("sandbox;") and "script-src 'none'" in csp,
                f"{v.status_code} {csp[:60]}",
            )
            d = c.get(f"/b/{bid}/documents/{did}/download/")
            P.check(f"HTML download as {who} refused (409)", d.status_code == 409, short(d))
        k = common.api_client(w["keys"]["content:read"]).get(
            BASE + f"/api/office/clients/{A['afm']}/files/{did}/"
        )
        P.check("HTML through the office API refused (409)", k.status_code == 409, short(k))
        v = owner.get(f"/b/{bid}/documents/{did}/view/")
        P.check(
            "HTML view opened as a page of its own: still sandboxed",
            "sandbox;" in v.headers.get("Content-Security-Policy", "")
            and "allow-scripts" not in v.headers.get("Content-Security-Policy", ""),
        )

    # ---- fields: size, encoding, duplicates
    r = owner.post_json(send, {"body": "α" * 30001})
    refused("message body of 30,001 chars refused", r)
    r = owner.post(
        send, data=json.dumps({"body": "x" * 1_100_000}), headers={"Content-Type": "application/json"}
    )
    refused("JSON body over 1 MB refused", r)
    r = owner.post(send, data={"body": "x" * (66 * MB)})
    refused("form body over 65 MB refused", r)
    r = owner.post(
        send,
        data="&".join(f"f{i}=1" for i in range(5000)),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    refused("5,000 form fields refused", r)
    r = owner.post(send, data=b'{"body": "\xff\xfe abc"}', headers={"Content-Type": "application/json"})
    refused("invalid UTF-8 in JSON refused", r)
    r = owner.post(
        send, data=b"body=%FF%FE+abc", headers={"Content-Type": "application/x-www-form-urlencoded"}
    )
    P.check(
        "invalid UTF-8 in a form: refused or stored replaced, no 500", r.status_code in (201, 400), short(r)
    )
    r = owner.post(send, data=b'{"body": "a", "body": "b"}', headers={"Content-Type": "application/json"})
    refused("duplicate JSON key refused", r)
    r = owner.post(send, data=[("body", "a"), ("body", "b")])
    refused("duplicate form field refused", r)
    r = owner.post(send, data=b'["body"]', headers={"Content-Type": "application/json"})
    refused("JSON array instead of object refused", r)
    r = owner.post_json(send, {"body": {"$gt": ""}})
    refused("object where text is read refused", r)
    r = owner.post_json(send, {"body": "x", "reply_to": "not-a-uuid"})
    refused("reply_to not a UUID refused", r, (400, 404))
    r = owner.get(f"/b/{bid}/documents/?before=%FF%FE&from=you", headers={"Accept": "application/json"})
    P.check("invalid UTF-8 in a query string: no 500", r.status_code < 500, short(r))
    r = owner.get(f"/b/{bid}/messages/?ref=" + "%E2%80%AE" * 400)
    P.check("huge ref query: no 500", r.status_code < 500, short(r))
    r = owner.get(f"/b/{bid}/documents/%FF/view/")
    P.check("invalid UTF-8 in the path: 404", r.status_code in (400, 404), short(r))
    xss = "<script>alert(1)</script><img src=x onerror=alert(2)>"
    r = owner.post_json(send, {"body": xss})
    page = admin.get(f"/b/{bid}/messages/", headers={"Accept": "text/html"})
    # Raw markup only: an escaped file name from the uploads above («&lt;img … alert(7)&gt;») is text, as it should be.
    P.check(
        "message with markup is escaped on the office's page",
        r.status_code == 201
        and "<script>alert(1)" not in page.text
        and "<img src=x onerror" not in page.text,
        short(page),
    )

    # ---- numbers: month figures
    figures = f"/b/{bid}/office/figures/"
    good = {"month": "2026-08", "income": "1.234,56", "expenses": "0"}
    P.check("figures: normal month saved", admin.post_json(figures, good).status_code == 201)
    for label, change in [
        ("negative income", {"income": "-5"}),
        ("NaN", {"income": "NaN"}),
        ("Infinity", {"income": "Infinity"}),
        ("1e400 number", None),
        ("13 digits", {"income": "9999999999999"}),
        ("3 decimals", {"income": "0,001"}),
        ("bool", {"income": True}),
        ("list", {"income": [1]}),
        ("month 13", {"month": "2026-13"}),
        ("month 1999", {"month": "1999-01"}),
        ("future month", {"month": "2099-01"}),
        ("as_of 31 Sept", {"month": "2026-09", "as_of": "2026-09-31"}),
        ("as_of other month", {"as_of": "2026-01-01"}),
        ("as_of year 0", {"as_of": "0000-01-01"}),
    ]:
        if change is None:
            r = admin.post(
                figures,
                data=b'{"month": "2026-08", "income": 1e400, "expenses": 0}',
                headers={"Content-Type": "application/json"},
            )
        else:
            r = admin.post_json(figures, {**good, **change})
        refused(f"figures: {label} refused", r)
    r = admin.post_json(figures, {**good, "income": "999999999999,99"})
    P.check("figures: 12-digit amount accepted (fits the column)", r.status_code == 201, short(r))
    r = admin.post_json(figures, good)  # put it back
    api = common.api_client(w["keys"]["numbers:write"])
    r = api.post(
        BASE + "/api/office/figures/",
        data=b'{"items": [{"afm": "%s", "months": [{"month": "2026-07", "income": 1e400, "expenses": -0.0}]}]}'
        % A["afm"].encode(),
        headers={"Content-Type": "application/json"},
    )
    P.check("API figures: 1e400 refused per item, no 500", r.status_code in (207, 400), short(r))
    r = api.post(
        BASE + "/api/office/figures/",
        json={
            "items": [
                {"afm": A["afm"], "months": [{"month": "2026-07", "income": "1", "expenses": "1"}] * 37}
            ]
        },
    )
    P.check(
        "API figures: 37 months refused",
        r.status_code == 400
        or r.status_code == 207
        and not any(item.get("ok") for item in r.json().get("results", [])),
        short(r),
    )

    # ---- payments: amounts, RF codes, dates
    create = f"/b/{bid}/office/obligations/create/"
    pay = {
        "category": "vat",
        "amount": "412,30",
        "code": rf_code(f"PRB{w['run']}"),
        "due_date": common.ahead(55),
    }
    r = admin.post_json(create, pay)
    P.check("payment: valid RF accepted", r.status_code == 201, short(r))
    r = admin.post_json(
        create,
        {
            **pay,
            "code": " " + rf_code(f"PRB{w['run']}").lower()[:4] + " " + rf_code(f"PRB{w['run']}")[4:] + " ",
        },
    )
    P.check("payment: valid RF in lowercase with spaces accepted", r.status_code == 201, short(r))
    good_rf = rf_code(f"PRB{w['run']}")
    bad_rf = good_rf[:2] + f"{(int(good_rf[2:4]) + 1) % 100:02d}" + good_rf[4:]
    for label, change in [
        ("RF wrong check digits", {"code": bad_rf}),
        ("RF too long", {"code": rf_code("A" * 22)}),
        ("9-digit code", {"code": "123456789"}),
        ("RF with symbols", {"code": "RF18<script>"}),
        ("empty code", {"code": ""}),
        ("negative amount", {"amount": "-1"}),
        ("zero amount", {"amount": "0"}),
        ("NaN amount", {"amount": "NaN"}),
        ("huge amount", {"amount": "1" * 20}),
        ("unknown category", {"category": "bribe"}),
        ("Feb 30", {"due_date": "2026-02-30"}),
        ("date text", {"due_date": "αύριο"}),
        ("naive due_at", {"due_date": "", "due_at": "2026-12-01T10:00"}),
    ]:
        r = admin.post_json(create, {**pay, **change})
        refused(f"payment: {label} refused", r)
    r = admin.post_json(create, {**pay, "code": "1234567890"})
    P.check("payment: 10-digit numeric code accepted", r.status_code == 201, short(r))
    deadline = {"title": "Δοκιμή ημερομηνίας", "action_text": "Τίποτα."}
    for label, change in [
        ("year 1", {"due_date": "0001-01-01"}),
        ("year 9999", {"due_date": "9999-12-31"}),
        ("1900", {"due_date": "1900-01-01"}),
        ("due_at year 9999 -12:00", {"due_at": "9999-12-31T23:00:00-12:00"}),
        ("due_at year 1 +14:00", {"due_at": "0001-01-01T00:30:00+14:00"}),
        ("reminders 91", {"due_date": common.ahead(60), "reminders": "91"}),
        ("9 reminders", {"due_date": common.ahead(60), "reminders": "1,2,3,4,5,6,7,8,9"}),
    ]:
        r = admin.post_json(create, {**deadline, **change})
        refused(
            f"deadline {label}: refused", r
        )  # outside the years a deadline may have, or too many reminders
    api = common.api_client(w["keys"]["obligations:write"])
    for label, due in [
        ("API due_date 9999-12-31", {"due_date": "9999-12-31"}),
        ("API due_at 9999 -12:00", {"due_at": "9999-12-31T23:00:00-12:00"}),
        ("API due_date 0001-01-01", {"due_date": "0001-01-01"}),
    ]:
        r = api.post(
            BASE + "/api/office/obligations/",
            json={
                "items": [
                    {
                        "afm": A["afm"],
                        "key": f"probe-date-{label}-{uuid.uuid4().hex[:6]}",
                        "title": "x",
                        "action_text": "y",
                        **due,
                    }
                ]
            },
        )
        results = r.json().get("results", []) if r.status_code == 207 else []
        P.check(
            f"{label}: refused for its item",
            len(results) == 1
            and results[0].get("ok") is False
            and results[0].get("error") in ("invalid_due_date", "due_in_past"),
            short(r),
        )
    return P.done()


if __name__ == "__main__":
    sys.exit(main())
