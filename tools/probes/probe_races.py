"""Area 3: double actions and races. Double-clicked upload, approval, «Πλήρωσα» and «Αποστολή σε πελάτες» (25
clients); two devices of one person acting at once; one activation link opened in two browsers at the same moment.
Each must have exactly one effect.

    python tools/probes/probe_races.py
"""

import asyncio
import sys
import threading
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
from common import Probe, short, valid_afm  # noqa: E402

P = Probe("3 double actions and races")
PDF = b"%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF\n"


def together(*calls):
    """Run the calls at the same moment (a barrier), return their responses in order."""
    barrier = threading.Barrier(len(calls))
    out = [None] * len(calls)

    def run(i, fn):
        barrier.wait()
        try:
            out[i] = fn()
        except Exception as e:  # a dropped connection is a result too
            out[i] = e

    threads = [threading.Thread(target=run, args=(i, fn)) for i, fn in enumerate(calls)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    return out


def status(r):
    return getattr(r, "status_code", type(r).__name__)


def count(sql):
    return int(common.psql(sql) or 0)


PIN = "408263"  # every synthetic device's PIN; not one the app refuses as obvious, as 135790 came to be


async def activate_twice(link):
    """Two browsers press «Αποδέχομαι και ενεργοποιώ» on one link at once."""
    from playwright.async_api import async_playwright

    chrome = common.chrome()
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            executable_path=chrome,
            args=["--host-resolver-rules=MAP localhost 127.0.0.1"],
        )
        pages = []
        for _ in range(2):
            ctx = await browser.new_context(locale="el-GR")
            page = await ctx.new_page()
            await page.goto(link)
            pages.append(page)

        async def press(page):
            await page.locator("#activation-form button").click()
            try:
                await page.locator("#pin-form").wait_for(timeout=10_000)  # the browser that started it
                await page.locator("#pin-form [name=pin]").fill(PIN)
                await page.locator("#pin-form [name=repeat]").fill(PIN)
                await page.locator("#pin-form button").click()
                await page.wait_for_url(lambda url: "/activate/" not in url, timeout=20_000)
                return "activated"
            except Exception:
                return "stayed"

        results = await asyncio.gather(*(press(pg) for pg in pages))
        await browser.close()
        return results


def main():
    w = common.load_world()
    A, B = w["clients"]["A"], w["clients"]["B"]
    a1, a2 = common.client(w, "ownerA"), common.client(w, "ownerA2")
    admin = common.client(w, "admin")
    bid = A["id"]

    # Double-clicked upload: the page names the send (client_reference); two requests at once make one file.
    ref = f"probe-dbl-{uuid.uuid4().hex[:8]}"
    before = count(f"select count(*) from documents_document where business_id='{bid}'")
    rs = together(
        *[
            lambda: a1.post(
                f"/b/{bid}/documents/upload/",
                data={"client_reference": ref},
                files={"file": ("dbl.pdf", PDF, "application/pdf")},
            )
        ]
        * 2
    )
    after = count(f"select count(*) from documents_document where business_id='{bid}'")
    P.check(
        "double-click upload with one reference: one file",
        after - before == 1,
        f"answers {[status(r) for r in rs]}, files +{after - before}",
    )
    rs = together(
        *[
            lambda: a1.post(
                f"/b/{bid}/documents/upload/", files={"file": ("dbl2.pdf", PDF, "application/pdf")}
            )
        ]
        * 2
    )
    after2 = count(f"select count(*) from documents_document where business_id='{bid}'")
    P.info(
        "double-click upload without a reference",
        f"answers {[status(r) for r in rs]}, files +{after2 - after} "
        "(the page always sends a reference: check static/app.js)",
    )

    # Double-clicked message with one reference.
    ref = f"probe-msg-{uuid.uuid4().hex[:8]}"
    before = count(f"select count(*) from messaging_message where business_id='{bid}'")
    rs = together(
        *[lambda: a1.post_json(f"/b/{bid}/messages/send/", {"body": "διπλό", "client_reference": ref})] * 3
    )
    after = count(f"select count(*) from messaging_message where business_id='{bid}'")
    P.check(
        "triple-click message with one reference: one message",
        after - before == 1,
        f"answers {[status(r) for r in rs]}, messages +{after - before}",
    )

    # Approval decided twice at once, and by two devices of the same person.
    for label, clients in [("double-click", (a1, a1)), ("two devices", (a1, a2))]:
        made = admin.post_json(
            f"/b/{bid}/approvals/create/",
            {
                "kind": "office_prepared",
                "approver": A["owner_person"],
                "title": f"Έγκριση {label}",
                "description": "x",
            },
        )
        aid = made.json()["id"]
        rs = together(
            lambda: clients[0].post_json(
                f"/b/{bid}/approvals/{aid}/decide/", {"decision": "approved", "version": 1}
            ),
            lambda: clients[1].post_json(
                f"/b/{bid}/approvals/{aid}/decide/", {"decision": "rejected", "version": 1}
            ),
        )
        codes = sorted(status(r) for r in rs)
        # The audit columns are event and object_id; one decision is recorded once.
        events = count(
            f"select count(*) from audit_auditevent where object_id='{aid}' "
            "and event in ('approval.approved','approval.rejected')"
        )
        decision = common.psql(f"select decision from approvals_approval where id='{aid}'")
        P.check(
            f"approval {label}: one decision wins, the other 409",
            codes == [200, 409] and decision in ("approved", "rejected") and events == 1,
            f"answers {codes}, decision {decision}, audit events {events}",
        )

    # «Πλήρωσα» pressed twice at once, and on two devices.
    for label, clients in [("double-click", (a1, a1)), ("two devices", (a1, a2))]:
        made = admin.post_json(
            f"/b/{bid}/office/obligations/create/",
            {"category": "vat", "amount": "10,00", "code": "1234567890", "due_date": common.ahead(60)},
        )
        oid = made.json()["id"]
        notes_before = count(f"select count(*) from notifications_notification where business_id='{bid}'")
        rs = together(
            *[
                lambda c=c: c.post_json(
                    f"/b/{bid}/obligations/{oid}/action/", {"action": "submit", "revision": 0}
                )
                for c in clients
            ]
        )
        rev = common.psql(f"select revision from obligations_obligation where id='{oid}'")
        if all(status(r) == 409 for r in rs):  # revision numbering starts at 1
            rs = together(
                *[
                    lambda c=c: c.post_json(
                        f"/b/{bid}/obligations/{oid}/action/", {"action": "submit", "revision": int(rev)}
                    )
                    for c in clients
                ]
            )
        notes = (
            count(f"select count(*) from notifications_notification where business_id='{bid}'") - notes_before
        )
        dupes = count(
            f"select count(*) from (select recipient_id, channel, event_key from notifications_notification "
            f"where obligation_id='{oid}' group by 1,2,3 having count(*) > 1) d"
        )
        submits = count(
            f"select count(*) from audit_auditevent where event='obligation.submit' and object_id='{oid}'"
        )
        state = common.psql(f"select status from obligations_obligation where id='{oid}'")
        # Said once: one audit event, the first press's time, each office notice once.
        P.check(
            f"«Πλήρωσα» {label}: received once, one record, each office notice once",
            state == "received" and dupes == 0 and submits == 1,
            f"answers {[status(r) for r in rs]}, notices +{notes}, duplicated notices {dupes}, audit submits {submits}",
        )

    # «Αποστολή σε πελάτες» to 25 clients, the same send twice at once and once more later.
    clients = [c["id"] for c in w["clients"].values()]
    extra = w.setdefault("race_clients", [])
    while len(clients) + len(extra) < 25:
        afm = valid_afm(f"7{len(extra):02d}{w['run'] % 100000:05d}")
        r = admin.post_json(
            "/office/clients/",
            {
                "name": f"SYNTHETIC Πελάτης R{len(extra)}",
                "afm": afm,
                "owner_email": f"race{len(extra)}.{w['run']}@probe.example.test",
            },
        )
        if r.status_code != 201:
            P.check("make 25 clients for the send", False, short(r))
            break
        extra.append(r.json()["business_id"])
    common.save_world(w)
    targets = (clients + extra)[:25]
    key = str(uuid.uuid4())
    body = {"kind": "message", "clients": targets, "body": f"Ενημέρωση προς όλους {key[:8]}", "send_key": key}
    ids = ",".join(f"'{t}'" for t in targets)
    before = count(f"select count(*) from messaging_message where business_id in ({ids})")
    import time

    t = time.perf_counter()
    rs = together(
        lambda: admin.post_json("/office/send/", body), lambda: admin.post_json("/office/send/", body)
    )
    took = time.perf_counter() - t
    mid = count(f"select count(*) from messaging_message where business_id in ({ids})")
    r3 = admin.post_json("/office/send/", body)
    after = count(f"select count(*) from messaging_message where business_id in ({ids})")
    P.check(
        "send to 25, double-clicked: 25 messages, not 50",
        mid - before == 25,
        f"answers {[status(r) for r in rs]}, messages +{mid - before}, {took:.1f}s",
    )
    P.check(
        "send to 25 again later (lost answer): still 25",
        after - before == 25 and status(r3) in (200, 201),
        f"answer {status(r3)}, messages +{after - before}",
    )
    body26 = {**body, "clients": targets + [str(uuid.uuid4())], "send_key": str(uuid.uuid4())}
    r = admin.post_json("/office/send/", body26)
    P.check("send to 26 refused (413)", status(r) == 413, short(r))

    # One activation link, two browsers at once: exactly one device.
    made = admin.post_json(f"/b/{B['id']}/people/extra-device/", {"person_id": B["owner_person"]})
    if P.check("office issues a device link for owner B", made.status_code in (200, 201), short(made)):

        def devices():
            return count(
                f"select count(*) from accounts_device d join accounts_person p on p.id=d.person_id "
                f"where p.email='{B['owner_email']}' and d.revoked_at is null"
            )

        before = devices()
        results = asyncio.run(activate_twice(made.json()["activation_url"]))
        after = devices()
        P.check(
            "activation link in two browsers at once: one device",
            after - before == 1,
            f"browsers {results}, devices +{after - before}",
        )
    return P.done()


if __name__ == "__main__":
    sys.exit(main())
