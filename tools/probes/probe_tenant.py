"""Area 1: tenant isolation. Client A's devices, the clerk, another firm's office and single-scope office keys try
client B's things (in the URL, in POST bodies, by id), and every refusal must look the same as for an id that does
not exist (status, body, and roughly the time taken).

    python tools/probes/probe_tenant.py
"""

import statistics
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
from common import BASE, Probe, short  # noqa: E402

P = Probe("1 tenant isolation")


def same_refusal(name, a, b):
    """Two refusals must be indistinguishable: same status and same JSON body."""
    ok = a.status_code == b.status_code and a.status_code in (401, 403, 404, 405) and a.content == b.content
    P.check(name, ok, f"existing {short(a)} vs unknown {short(b)}")


def timing(c, method, url_existing, url_unknown, n=40, **kw):
    """Medians of interleaved requests (existing, unknown, existing, ...), after a warm-up."""
    times = {url_existing: [], url_unknown: []}
    for i in range(n + 5):
        for url in (url_existing, url_unknown) if i % 2 else (url_unknown, url_existing):
            t = time.perf_counter()
            getattr(c, method)(url, **kw)
            if i >= 5:
                times[url].append(time.perf_counter() - t)
    return statistics.median(times[url_existing]), statistics.median(times[url_unknown])


def main():
    w = common.load_world()
    A, B, _C = w["clients"]["A"], w["clients"]["B"], w["clients"]["C"]
    a = common.client(w, "ownerA")
    unknown = str(uuid.uuid4())
    json_hdr = {"Accept": "application/json"}

    # Client A's owner on client B's pages, by B's own URL: same answer as for a business that does not exist.
    for path in [
        "",
        "messages/",
        "api/messages/",
        "documents/",
        "documents/bank/",
        "documents/voice/",
        "numbers/",
        "business/",
        "people/",
        "notifications/",
        "calendar.ics",
        "updates/",
        "office/",
        f"obligations/{B['deadline']}/",
        f"documents/{B['doc']}/view/",
        f"documents/{B['doc']}/download/",
        f"documents/{B['doc']}/reader/",
    ]:
        r1 = a.get(f"/b/{B['id']}/{path}", headers=json_hdr)
        r2 = a.get(
            f"/b/{unknown}/{path.replace(B['deadline'], unknown).replace(B['doc'], unknown)}",
            headers=json_hdr,
        )
        same_refusal(f"A->B GET {path or 'today'}", r1, r2)
    # The same as a browser would ask (HTML): no redirect to sign-in that differs, no 500.
    r1 = a.get(f"/b/{B['id']}/", headers={"Accept": "text/html"})
    r2 = a.get(f"/b/{unknown}/", headers={"Accept": "text/html"})
    P.check(
        "A->B GET today as a page: same as unknown",
        (r1.status_code, r1.content) == (r2.status_code, r2.content),
        f"{r1.status_code} vs {r2.status_code}",
    )

    # B's objects through A's own URL (object ids of another tenant).
    for path in [
        "obligations/{x}/",
        "documents/{x}/view/",
        "documents/{x}/download/",
        "documents/{x}/reader/",
        "numbers/{x}/",
    ]:
        for label, obj in [("deadline", B["deadline"]), ("doc", B["doc"])]:
            r1 = a.get(f"/b/{A['id']}/" + path.format(x=obj), headers=json_hdr)
            r2 = a.get(f"/b/{A['id']}/" + path.format(x=unknown), headers=json_hdr)
            same_refusal(f"A's URL with B's {label}: GET {path.format(x='<id>')}", r1, r2)
    posts = [
        (
            f"approvals/{B['approval']}/decide/",
            f"approvals/{unknown}/decide/",
            {"decision": "approved", "version": 1},
        ),
        (f"decisions/{B['decision']}/confirm/", f"decisions/{unknown}/confirm/", {"version": 1}),
        (
            f"obligations/{B['payment']}/action/",
            f"obligations/{unknown}/action/",
            {"action": "submit", "revision": 1},
        ),
        (f"messages/{B['msg_office']}/read/", f"messages/{unknown}/read/", {}),
        (f"notifications/{B['msg_office']}/open/", f"notifications/{unknown}/open/", {}),
    ]
    for existing, missing, body in posts:
        r1 = a.post_json(f"/b/{A['id']}/{existing}", body)
        r2 = a.post_json(f"/b/{A['id']}/{missing}", body)
        same_refusal(
            f"A's URL with B's id: POST {existing.split('/')[0]}/<id>/{existing.split('/')[2]}", r1, r2
        )
    # In POST bodies: B's file attached to A's message, as a reply to B's message, in an approval, in a bank pack.
    r = a.post_json(f"/b/{A['id']}/messages/send/", {"body": "δείτε το", "document_id": B["doc"]})
    P.check("POST body: A's message with B's document_id refused", r.status_code in (400, 403, 404), short(r))
    r = a.post_json(f"/b/{A['id']}/messages/send/", {"body": "απάντηση", "reply_to": B["msg_owner"]})
    P.check(
        "POST body: A's message replying to B's message refused", r.status_code in (400, 403, 404), short(r)
    )
    r = a.post_json(
        f"/b/{A['id']}/approvals/create/",
        {"kind": "internal", "approver": B["owner_person"], "title": "x", "document_id": B["doc"]},
    )
    P.check(
        "POST body: approval with B's approver/document refused", r.status_code in (400, 403, 404), short(r)
    )
    r = a.post_json(f"/b/{A['id']}/documents/bank-pack/", {"ids": [B["doc"]]})
    P.check(
        "POST body: bank pack with B's document refused", r.status_code in (400, 403, 404, 405, 410), short(r)
    )
    # Writes into B by B's URL.
    r1 = a.post_json(f"/b/{B['id']}/messages/send/", {"body": "γεια"})
    r2 = a.post_json(f"/b/{unknown}/messages/send/", {"body": "γεια"})
    same_refusal("A->B POST messages/send", r1, r2)
    r1 = a.post(
        f"/b/{B['id']}/documents/upload/", files={"file": ("x.pdf", b"%PDF-1.4\n%%EOF\n", "application/pdf")}
    )
    r2 = a.post(
        f"/b/{unknown}/documents/upload/", files={"file": ("x.pdf", b"%PDF-1.4\n%%EOF\n", "application/pdf")}
    )
    same_refusal("A->B POST documents/upload (multipart)", r1, r2)
    stored = common.psql(f"select count(*) from documents_document where business_id='{B['id']}'")
    P.check("A's upload to B stored nothing at B", stored == "1", f"B has {stored} documents")

    # Timing: B's existing document through A's URL vs an unknown id.
    t1, t2 = timing(
        a,
        "get",
        f"/b/{A['id']}/documents/{B['doc']}/view/",
        f"/b/{A['id']}/documents/{unknown}/view/",
        headers=json_hdr,
    )
    P.check(
        "timing: B's doc vs unknown id (median within 50% or 15 ms)",
        abs(t1 - t2) < max(0.015, 0.5 * min(t1, t2)),
        f"{t1 * 1000:.1f} ms vs {t2 * 1000:.1f} ms",
    )
    t1, t2 = timing(a, "get", f"/b/{B['id']}/", f"/b/{unknown}/", headers=json_hdr)
    P.check(
        "timing: B's business vs unknown business",
        abs(t1 - t2) < max(0.015, 0.5 * min(t1, t2)),
        f"{t1 * 1000:.1f} ms vs {t2 * 1000:.1f} ms",
    )

    # Another firm's office person on firm 1's clients, and firm 1's admin on firm 2's client.
    if "firm2" in w["sessions"]:
        f2 = common.client(w, "firm2")
        for path in ["", "office/", "messages/", f"documents/{A['doc']}/view/"]:
            r1 = f2.get(f"/b/{A['id']}/{path}", headers=json_hdr)
            r2 = f2.get(f"/b/{unknown}/{path.replace(A['doc'], unknown)}", headers=json_hdr)
            same_refusal(f"firm2 office -> firm1 client GET {path or 'today'}", r1, r2)
        r = f2.post_json(f"/b/{A['id']}/messages/send/", {"body": "x"})
        P.check("firm2 office -> firm1 client POST message refused", r.status_code in (403, 404), short(r))
        admin = common.client(w, "admin")
        r1 = admin.get(f"/b/{w['firm2']['business']}/office/", headers=json_hdr)
        r2 = admin.get(f"/b/{unknown}/office/", headers=json_hdr)
        same_refusal("firm1 admin -> firm2 client GET office/", r1, r2)
        r = f2.get("/office/", headers=json_hdr)
        listed = A["id"] in r.text or A["afm"] in r.text
        P.check("firm2's start page does not list firm1's clients", not listed, short(r))

    # Office API keys: scopes, firms, objects of other clients.
    keys = w["keys"]
    calls = {
        "clients:read": ("get", "/api/office/clients/", None),
        "content:read": ("get", f"/api/office/clients/{A['afm']}/messages/", None),
        "numbers:write": (
            "post",
            "/api/office/figures/",
            {"items": [{"afm": A["afm"], "months": [{"month": "2026-08", "income": "10", "expenses": "5"}]}]},
        ),
        "obligations:write": (
            "post",
            "/api/office/obligations/",
            {
                "items": [
                    {
                        "afm": A["afm"],
                        "key": f"probe-scope-{w['run']}",
                        "title": "Δοκιμή",
                        "action_text": "Τίποτα.",
                        "due_date": common.ahead(70),
                    }
                ]
            },
        ),
        "messages:write": (
            "post",
            "/api/office/messages/",
            {"items": [{"afm": A["afm"], "key": f"probe-scope-msg-{w['run']}", "body": "Δοκιμή"}]},
        ),
        # The two scope families added last, each allowed only with its own key.
        "requests:write": (
            "post",
            "/api/office/requests/",
            {"items": [{"afm": A["afm"], "key": f"probe-scope-req-{w['run']}", "lines": ["Δοκιμή"]}]},
        ),
        "activity:read": ("get", f"/api/office/clients/{A['afm']}/activity/", None),
    }
    made_line = None
    for scope, key in keys.items():
        if scope == "all":
            continue
        s = common.api_client(key)
        for target, (method, path, body) in calls.items():
            r = s.get(BASE + path) if method == "get" else s.post(BASE + path, json=body)
            if target == scope:
                # A write is allowed only if each of its items was done, not only the call, and an answer
                # with no items is no write at all.
                results = [] if method == "get" else r.json().get("results", [])
                done = method == "get" or (
                    len(results) == len(body["items"]) and all(i.get("ok") for i in results)
                )
                P.check(
                    f"key {scope}: its own call allowed", r.status_code in (200, 201, 207) and done, short(r)
                )
                if target == "requests:write" and done:
                    made_line = results[0]["lines"][0]
            else:
                P.check(
                    f"key {scope}: {target} call refused 403",
                    r.status_code == 403 and "office_key_scope" in r.text,
                    short(r),
                )
        # Its own route, the activity:read scope's second.
        r = s.get(BASE + f"/api/office/clients/{A['afm']}/security/")
        if scope == "activity:read":
            P.check(
                "key activity:read: the security changes allowed",
                r.status_code == 200 and "events" in r.json(),
                short(r),
            )
        else:
            P.check(
                f"key {scope}: the security changes refused 403",
                r.status_code == 403 and "office_key_scope" in r.text,
                short(r),
            )
        r = s.post(
            BASE + f"/api/office/clients/{A['afm']}/files/",
            files={"file": ("a.pdf", b"%PDF-1.4\n%%EOF")},
            data={"metadata": "{}"},
        )
        if scope != "files:write":
            P.check(f"key {scope}: file upload refused 403", r.status_code == 403, short(r))
        line = made_line if scope == "requests:write" and made_line else unknown
        r = s.post(
            BASE + "/api/office/requests/close/",
            json={"items": [{"afm": A["afm"], "line": line, "revision": 0}]},
        )
        if scope != "requests:write":
            P.check(f"key {scope}: closing a request line refused 403", r.status_code == 403, short(r))
        else:  # a line it made itself, closed
            P.check(
                "key requests:write: closing its own line closes it",
                r.status_code == 200
                and r.json()["results"] == [{"afm": A["afm"], "ok": True, "line": line, "status": "closed"}],
                short(r),
            )
    s = common.api_client(keys["all"])
    firm2_afm = "000000001"
    r1 = s.get(BASE + f"/api/office/clients/{firm2_afm}/")
    r2 = s.get(BASE + "/api/office/clients/123456789/")
    P.check(
        "key: another firm's client answers as an unknown ΑΦΜ",
        (r1.status_code, r1.content) == (r2.status_code, r2.content),
        f"{short(r1)} vs {short(r2)}",
    )
    r1 = s.get(BASE + f"/api/office/clients/{A['afm']}/files/{B['doc']}/")
    r2 = s.get(BASE + f"/api/office/clients/{A['afm']}/files/{unknown}/")
    P.check(
        "key: B's file under A's ΑΦΜ answers as unknown",
        (r1.status_code, r1.content) == (r2.status_code, r2.content) and r1.status_code == 404,
        f"{short(r1)} vs {short(r2)}",
    )
    r = s.post(
        BASE + "/api/office/messages/",
        json={"items": [{"afm": firm2_afm, "key": f"x-{w['run']}", "body": "x"}]},
    )
    P.check(
        "key: message to another firm's client refused per item",
        r.status_code == 207 and not r.json()["results"][0]["ok"],
        short(r),
    )
    r = s.get(BASE + "/api/office/clients/", headers={"Authorization": "Bearer tmk_" + "A" * 43})
    P.check("forged key refused 401", r.status_code == 401, short(r))
    r = s.get(
        BASE + "/api/office/clients/",
        headers={
            "Cookie": "; ".join(f"{c['name']}={c['value']}" for c in w["sessions"]["admin"]),
            "Authorization": "",
        },
    )
    P.check("office API ignores the admin's session cookie (no key = 401)", r.status_code == 401, short(r))
    # A session cookie never opens the API, and a key never opens the pages.
    r = common.Client([], "nobody").get(
        f"/b/{A['id']}/", headers={"Authorization": "Bearer " + keys["all"], **json_hdr}
    )
    P.check("key on a business page is not a session (401)", r.status_code == 401, short(r))

    # The clerk loses client B: B's pages close at once; then the clerk is deactivated: every page closes.
    admin = common.client(w, "admin")
    clerk = common.client(w, "clerk")
    r = clerk.get(f"/b/{B['id']}/office/", headers=json_hdr)
    P.check("clerk opens B's office page before removal", r.status_code == 200, short(r))
    r = admin.post_json(
        "/office/assignments/",
        {"revoke": True, "staff_id": w["people"]["clerk_staff_id"], "business_id": B["id"]},
    )
    P.check("admin removes the clerk from B", r.status_code == 200, short(r))
    for path in ["office/", "messages/", "", f"documents/{B['doc']}/view/", f"obligations/{B['deadline']}/"]:
        r1 = clerk.get(f"/b/{B['id']}/{path}", headers=json_hdr)
        r2 = clerk.get(
            f"/b/{unknown}/{path.replace(B['doc'], unknown).replace(B['deadline'], unknown)}",
            headers=json_hdr,
        )
        same_refusal(f"removed clerk -> B GET {path or 'today'}", r1, r2)
    r = clerk.post_json("/office/send/", {"kind": "message", "clients": [B["id"]], "body": "x"})
    P.check(
        "removed clerk cannot send to B through «Αποστολή σε πελάτες»",
        r.status_code >= 400 or B["id"] not in str(r.json().get("sent", "")),
        short(r),
    )
    r = clerk.get("/office/", headers={"Accept": "text/html"})
    P.check(
        "removed clerk's start page no longer lists B",
        B["afm"] not in r.text and f"SYNTHETIC Πελάτης B {w['run']}" not in r.text,
        short(r),
    )
    r = clerk.get(f"/b/{A['id']}/office/", headers=json_hdr)
    P.check("clerk still opens A", r.status_code == 200, short(r))
    r = admin.post_json(f"/office/staff/{w['people']['clerk_staff_id']}/deactivate/", {})
    P.check("admin deactivates the clerk", r.status_code == 200, short(r))
    for path in [
        f"/b/{A['id']}/office/",
        f"/b/{A['id']}/",
        "/office/",
        f"/b/{A['id']}/documents/{A['doc']}/view/",
    ]:
        r = clerk.get(path, headers=json_hdr)
        P.check(
            f"deactivated clerk refused {path.split('/')[-2] or path}",
            r.status_code in (401, 403, 404),
            short(r),
        )
    r = clerk.post_json(f"/b/{A['id']}/messages/send/", {"body": "x"})
    P.check("deactivated clerk cannot write", r.status_code in (401, 403, 404), short(r))
    r = admin.post_json(f"/office/staff/{w['people']['clerk_staff_id']}/reinstate/", {})
    P.check("admin reinstates the clerk", r.status_code == 200, short(r))
    return P.done()


if __name__ == "__main__":
    sys.exit(main())
