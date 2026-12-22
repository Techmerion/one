"""Build the probes' synthetic world on probe_techmerion, through the app itself (the stack must be running).

One firm (bootstrap_office) with clients A, B and C; owners of A (two devices) and B; a second member of staff
(the clerk); office API keys, one per scope and one with all; content in A and B (messages, a client upload, a
deadline, a payment, an approval, a decision, a month's figures). A second firm (seed_synthetic) with its own office
person. Activations use Chromium's virtual authenticator, one browser context per device; the cookies are kept in
.runtime/probes/world.json for the probes' plain HTTP clients. Nothing secret is printed.

    python tools/probes/world.py [--fresh]   (--fresh: drop and remake probe_techmerion, restart the stack)
"""

import json
import random
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
from common import ORIGIN, valid_afm, rf_code  # noqa: E402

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
PDF = (
    b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj 2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj "
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF\n"
)


def launch(p):
    chrome = common.chrome()
    return p.chromium.launch(
        executable_path=chrome,
        args=["--host-resolver-rules=MAP localhost 127.0.0.1"],
    )


PIN = "408263"  # every synthetic device's PIN; not one the app refuses as obvious, as 135790 came to be


def choose_pin(page):
    """The PIN step of a new device: the PIN typed twice."""
    page.locator("#pin-form").wait_for(timeout=30_000)
    page.locator("#pin-form [name=pin]").fill(PIN)
    page.locator("#pin-form [name=repeat]").fill(PIN)
    page.locator("#pin-form button").click()


def device(browser):
    context = browser.new_context(locale="el-GR", viewport={"width": 1280, "height": 900})
    page = context.new_page()
    return context, page


def activate(browser, link):
    """A fresh device activated with the one-time link; returns (context, page, cookies)."""
    context, page = device(browser)
    page.goto(link)
    page.locator("#activation-form button").click()
    choose_pin(page)
    page.wait_for_url(lambda url: "/activate/" not in url, timeout=60_000)
    page.wait_for_load_state("networkidle")
    return context, page, context.cookies()


def page_api(page, path, data=None, files=None):
    """POST from inside the page, as the app's own scripts do (CSRF header from the cookie)."""
    import base64

    upload = {k: {**v, "buffer": base64.b64encode(v["buffer"]).decode()} for k, v in (files or {}).items()}
    status, body = page.evaluate(
        """async ([path, data, upload]) => {
        const csrf = decodeURIComponent((document.cookie.split("; ").find(x => x.startsWith("csrftoken=")) || "=").split("=")[1]);
        const headers = {"X-CSRFToken": csrf, "Accept": "application/json"};
        let payload;
        if (Object.keys(upload).length) {
            payload = new FormData();
            for (const [k, v] of Object.entries(data)) payload.append(k, v);
            for (const [k, f] of Object.entries(upload)) {
                const bytes = Uint8Array.from(atob(f.buffer), c => c.charCodeAt(0));
                payload.append(k, new Blob([bytes], {type: f.mimeType}), f.name);
            }
        } else { payload = JSON.stringify(data); headers["Content-Type"] = "application/json"; }
        const r = await fetch(path, {method: "POST", credentials: "same-origin", headers, body: payload});
        return [r.status, await r.text()];
    }""",
        [path, data or {}, upload],
    )
    if status >= 400:
        raise SystemExit(f"{path}: {status} {body[:300]}")
    return json.loads(body)


def person_ids(page, business_id):
    html = page.evaluate(
        "async (u) => (await fetch(u, {credentials: 'same-origin'})).text()", f"/b/{business_id}/people/"
    )
    found = {}
    for pid, label in re.findall(r'<option value="(\d+)">([^<]+)', html):
        found.setdefault(label.split(" (")[0].split(" · ")[0].strip(), pid)
    return found


def main():
    if "--fresh" in sys.argv:
        common.stop_stack()
        common.provision()
        # As tests/e2e/stack.py does: the hashed static files of this checkout (staticfiles/ is git-ignored). A file
        # missing from the manifest fails every page (and core/http.py answers it as a 400 invalid_request).
        common.manage("collectstatic", "--noinput")
        common.start_stack()
    run = random.randint(100000, 999999)
    world = {"run": run, "clients": {}, "sessions": {}, "keys": {}, "people": {}}
    out = common.manage(
        "bootstrap_office",
        "--firm",
        "SYNTHETIC Γραφείο Probe",
        "--business",
        "SYNTHETIC Γραφείο",
        "--afm",
        valid_afm("09900000"),
        "--email",
        "admin@probe.example.test",
    )
    if out.returncode:
        raise SystemExit("bootstrap_office failed: " + out.stderr[-300:])
    admin_link = next(line.strip() for line in out.stdout.splitlines() if "/activate/" in line)
    world["office_business"] = re.search(r"business ([0-9a-f-]{36})", out.stdout).group(1)
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = launch(p)
        admin_ctx, admin, cookies = activate(browser, admin_link)
        world["sessions"]["admin"] = cookies
        links = {}
        for label in "ABC":
            afm = valid_afm(f"8{label.encode()[0] % 10}{run:06d}")
            made = page_api(
                admin,
                "/office/clients/",
                {
                    "name": f"SYNTHETIC Πελάτης {label} {run}",
                    "afm": afm,
                    "owner_email": f"owner.{label.lower()}.{run}@probe.example.test",
                    "kads": "47.29",
                },
            )
            world["clients"][label] = {
                "id": made["business_id"],
                "afm": afm,
                "owner_email": f"owner.{label.lower()}.{run}@probe.example.test",
            }
            links[label] = made["activation_url"]
        staff = page_api(
            admin, "/office/staff/", {"email": f"clerk.{run}@probe.example.test", "role": "staff"}
        )
        world["people"]["clerk_staff_id"] = staff["staff_id"]
        _, _, world["sessions"]["clerk"] = activate(browser, staff["activation_url"])
        _, _, world["sessions"]["ownerA"] = activate(browser, links["A"])
        _, _, world["sessions"]["ownerB"] = activate(browser, links["B"])
        common.save_world(world)
        A, _B = world["clients"]["A"]["id"], world["clients"]["B"]["id"]
        for label in "AB":
            ids = person_ids(admin, world["clients"][label]["id"])
            world["clients"][label]["owner_person"] = ids[world["clients"][label]["owner_email"]]
            world["people"]["clerk_person"] = ids.get(f"clerk.{run}@probe.example.test")
            world["people"]["admin_person"] = ids.get("admin@probe.example.test")
        # A second device of owner A, issued by the office.
        extra = page_api(
            admin, f"/b/{A}/people/extra-device/", {"person_id": world["clients"]["A"]["owner_person"]}
        )
        _, _, world["sessions"]["ownerA2"] = activate(browser, extra["activation_url"])
        # Keys: one per scope, and one with every scope.
        for scope in SCOPES:
            world["keys"][scope] = page_api(
                admin, "/office/keys/", {"name": f"probe {scope}", "scopes": [scope], "days": 30}
            )["secret"]
        world["keys"]["all"] = page_api(
            admin, "/office/keys/", {"name": "probe all", "scopes": SCOPES, "days": 30}
        )["secret"]
        # Content in A and B.
        owner_pages = {}
        for label, who in (("A", "ownerA"), ("B", "ownerB")):
            ctx = browser.new_context(locale="el-GR")
            ctx.add_cookies([{**c} for c in world["sessions"][who]])
            owner_pages[label] = ctx.new_page()
            owner_pages[label].goto(f"{ORIGIN}/b/{world['clients'][label]['id']}/")
        due = (datetime.now(timezone.utc) + timedelta(days=9)).replace(microsecond=0)
        for label in "AB":
            c = world["clients"][label]
            b = c["id"]
            own = owner_pages[label]
            c["msg_office"] = page_api(
                admin, f"/b/{b}/messages/send/", {"body": f"Καλημέρα από το γραφείο ({label})."}
            )["id"]
            c["msg_owner"] = page_api(own, f"/b/{b}/messages/send/", {"body": f"Ευχαριστώ ({label})."})["id"]
            c["doc"] = page_api(
                own,
                f"/b/{b}/documents/upload/",
                {},
                {"file": {"name": f"timologio-{label}.pdf", "mimeType": "application/pdf", "buffer": PDF}},
            )["id"]
            c["deadline"] = page_api(
                admin,
                f"/b/{b}/office/obligations/create/",
                {"title": f"ΦΠΑ {label}", "action_text": "Ανεβάστε τα τιμολόγια.", "due_at": due.isoformat()},
            )["id"]
            c["payment"] = page_api(
                admin,
                f"/b/{b}/office/obligations/create/",
                {
                    "category": "vat",
                    "amount": "412,30",
                    "code": rf_code(f"{run}{ord(label)}"),
                    "due_date": (due + timedelta(days=3)).date().isoformat(),
                },
            )["id"]
            c["approval"] = page_api(
                admin,
                f"/b/{b}/approvals/create/",
                {
                    "kind": "office_prepared",
                    "approver": c["owner_person"],
                    "title": f"Πληρωμή ΕΦΚΑ {label}",
                    "description": "Εγκρίνετε για να την προγραμματίσουμε.",
                },
            )["id"]
            c["decision"] = page_api(
                admin,
                f"/b/{b}/office/decisions/",
                {"title": f"Βιβλία Β' κατηγορίας {label}", "proposal": "Συνθετική πρόταση."},
            )["id"]
            page_api(
                admin,
                f"/b/{b}/office/figures/",
                {"month": "2026-09", "income": "1000,00", "expenses": "400,00"},
            )
        browser.close()
    # A second firm with its own office person and two clients (the app's own synthetic seed).
    seed = common.manage("seed_synthetic")
    world["firm2"] = {"ok": seed.returncode == 0}
    if seed.returncode == 0:
        office2 = next(
            (
                line.split(": ", 1)[1].strip()
                for line in seed.stdout.splitlines()
                if line.startswith("office@example.test: ")
            ),
            None,
        )
        world["firm2"]["business"] = "11111111-1111-4111-8111-111111111111"
        if office2:
            with sync_playwright() as p:
                browser = launch(p)
                _, _, world["sessions"]["firm2"] = activate(browser, office2)
                browser.close()
    else:
        world["firm2"]["error"] = seed.stderr.strip().splitlines()[-1][:200] if seed.stderr.strip() else "?"
    common.save_world(world)
    print(
        "world ready: clients",
        ", ".join(f"{k}={v['id'][:8]}" for k, v in world["clients"].items()),
        "| sessions",
        ", ".join(world["sessions"]),
        "| keys",
        len(world["keys"]),
        "| firm2",
        world["firm2"].get("ok"),
    )


if __name__ == "__main__":
    main()
