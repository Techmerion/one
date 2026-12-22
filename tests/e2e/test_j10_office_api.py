"""Journey 10: the administrator makes keys on «Ρυθμίσεις γραφείου»; the office's automation calls the clients,
figures, files and messages endpoints (docs/integrations/OFFICE_API.md); a key without a scope is refused that call;
a key revoked between two calls stops at once."""

import hashlib
import json

from .content import pdf
from .flows import SCOPES, SUBMIT, api, make_key, wait_ready

AUTOMATIC = "Το γραφείο · αυτόματο μήνυμα"


def test_office_api_keys_scopes_and_revocation(office, make_client, stack):
    desk = office.admin
    client = make_client("desktop")
    owner = client.owner
    afm = client.afm
    # What the client sent, for the automation to read.
    owner.post(f"{client.path}messages/send/", {"body": "Συνθετική ερώτηση για το ΦΠΑ."})
    owner.post(
        f"{client.path}documents/upload/",
        {},
        {"file": ("Τιμολόγιο 2026-10.pdf", "application/pdf", pdf("SYNTHETIC invoice"))},
    )
    stack.wait_jobs()

    limited_id, limited = make_key(
        desk,
        "SYNTHETIC αυτοματισμός χωρίς μηνύματα",
        [s for s in SCOPES if s != "messages:write"],
        shot="j10-01-office-settings-keys",
    )
    status, me, _ = api(limited, "GET", "/api/office/")
    assert status == 200 and "messages:write" not in me["scopes"], me
    status, listing, _ = api(limited, "GET", "/api/office/clients/")
    assert status == 200 and afm in [c["afm"] for c in listing["clients"]], listing
    status, one, _ = api(limited, "GET", f"/api/office/clients/{afm}/")
    assert status == 200 and one["name"] == client.name, one

    # Figures from the office's systems: saved, then shown as myDATA's on the client's page.
    status, sent, _ = api(
        limited,
        "POST",
        "/api/office/figures/",
        {
            "items": [
                {
                    "afm": afm,
                    "months": [
                        {
                            "month": "2026-08",
                            "income": "2100.00",
                            "expenses": "1400.50",
                            "as_of": "2026-08-31",
                        }
                    ],
                }
            ]
        },
    )
    assert status == 200 and sent["results"][0]["ok"], sent
    status, again, _ = api(
        limited,
        "POST",
        "/api/office/figures/",
        {
            "items": [
                {
                    "afm": afm,
                    "months": [
                        {
                            "month": "2026-08",
                            "income": "2100.00",
                            "expenses": "1400.50",
                            "as_of": "2026-08-31",
                        }
                    ],
                }
            ]
        },
    )
    assert json.dumps(again, ensure_ascii=False).count("unchanged") == 1, again
    owner.goto(client.path, shot="j10-02-client-figures-from-office-systems")
    assert "με στοιχεία από τα συστήματα του γραφείου" in owner.body()

    # The client's messages and files: read, nothing marked read.
    status, messages, _ = api(limited, "GET", f"/api/office/clients/{afm}/messages/")
    assert status == 200 and any("Συνθετική ερώτηση" in m["body"] for m in messages["messages"]), messages
    status, files, _ = api(limited, "GET", f"/api/office/clients/{afm}/files/?on=sent")
    sent_file = next(f for f in files["files"] if f["name"].startswith("Τιμολόγιο"))
    status, raw, headers = api(limited, "GET", f"/api/office/clients/{afm}/files/{sent_file['id']}/")
    assert status == 200 and hashlib.sha256(raw).hexdigest() == sent_file["sha256"]
    assert {k.lower(): v for k, v in headers.items()}.get("x-techmerion-sha256") == sent_file["sha256"]
    desk.goto(f"/b/{client.id}/messages/", shot="j10-03-office-message-still-new")

    # A file for the client, checked and published at once.
    report = pdf(f"AFM {afm} period 2026-09 SYNTHETIC API report")
    meta = {
        "title": "Αναφορά Σεπτεμβρίου 2026 (API)",
        "period": "2026-09",
        "sha256": hashlib.sha256(report).hexdigest(),
        "key": f"e2e-api-report-{afm}",
    }
    status, made, _ = api(
        limited,
        "POST",
        f"/api/office/clients/{afm}/files/",
        {"metadata": json.dumps(meta, ensure_ascii=False)},
        {"file": (f"{afm}_2026-09_report.pdf", "application/pdf", report)},
    )
    assert status == 201 and made["created"], made

    # Without messages:write the call is refused, saying which scope.
    status, refused, _ = api(
        limited,
        "POST",
        "/api/office/messages/",
        {"items": [{"afm": afm, "key": "e2e-msg-1", "body": "Συνθετικό αυτόματο μήνυμα."}]},
    )
    assert status == 403 and refused["error"] == "office_key_scope", (status, refused)

    # A key with every scope sends a message; the client reads it as the office's automatic message.
    full_id, full = make_key(desk, "SYNTHETIC βοηθός με όλα")
    status, done, _ = api(
        full,
        "POST",
        "/api/office/messages/",
        {"items": [{"afm": afm, "key": "e2e-msg-1", "body": "Συνθετικό αυτόματο μήνυμα."}]},
    )
    assert status == 200 and done["done"] == 1, done
    stack.wait_jobs()
    owner.goto(f"{client.path}messages/", shot="j10-04-client-reads-automatic-message")
    assert AUTOMATIC in owner.body() and "Συνθετικό αυτόματο μήνυμα." in owner.body()
    desk.goto(f"/b/{client.id}/messages/", shot="j10-05-office-sees-assistant-label")
    assert "Βοηθός γραφείου" in desk.body()
    # The API's file passed the scan and the AI check and was published without a person (OFFICE_API.md).
    assert wait_ready(stack, made["id"]) == "published"
    owner.goto(f"{client.path}documents/", shot="j10-06-client-folder-api-file")
    assert "Αναφορά Σεπτεμβρίου 2026 (API)" in owner.body()

    # Revoked between two calls of the same automation: the next one is refused.
    assert api(limited, "GET", "/api/office/clients/")[0] == 200
    desk.goto("/office/settings/")
    revoke = desk.page.locator(f"form[action='/office/keys/{limited_id}/revoke/']")
    status, body = desk.submit(revoke.locator(SUBMIT), f"/office/keys/{limited_id}/revoke/")
    assert body["message"] == "Το κλειδί ανακλήθηκε.", body
    desk.shoot("j10-07-office-key-revoked")
    status, gone, _ = api(limited, "GET", "/api/office/clients/")
    assert status == 401 and gone["error"] == "office_key_refused", (status, gone)
    status, gone, _ = api(
        limited,
        "POST",
        "/api/office/figures/",
        {"items": [{"afm": afm, "months": [{"month": "2026-07", "income": "1.00", "expenses": "1.00"}]}]},
    )
    assert status == 401, status
    assert api(full, "GET", "/api/office/")[0] == 200, "revoking one key leaves the others"

    # Lost confirmation on the one-time office key form: transport failure and an empty
    # 200 `{}` body must show key-recovery guidance instead of «Αποθηκεύτηκε.» or a blind retry, and retrying after
    # an accepted POST whose response dropped cannot create a second active key in PostgreSQL.
    desk.goto("/office/settings/")
    before_live = int(stack.psql("SELECT count(*) FROM businesses_officekey WHERE revoked_at IS NULL"))
    form = desk.page.locator("form[action='/office/keys/']")
    form.locator("[name=name]").fill("SYNTHETIC lost response key")
    # 1) Empty 200 JSON body must NOT print «Αποθηκεύτηκε.»; it shows recovery guidance.
    desk.page.evaluate(
        """() => { const real = window.fetch; window.fetch = function (input, init) {
          if (!String((input && input.url) || input).includes('/office/keys/')) return real.apply(this, arguments);
          window.fetch = real; return Promise.resolve(new Response('{}', {status: 200})); }; }"""
    )
    form.locator(SUBMIT).click()
    desk.page.locator("#feedback.error", has_text="δεν μπορεί να εμφανιστεί ξανά").wait_for()
    assert "Αποθηκεύτηκε" not in desk.page.locator("#feedback").inner_text()
    # 2) Real POST accepted by Django, then transport drops before browser receives headers: shows recovery guidance,
    # and a forced second click with the same send code is refused 409 so only ONE new key exists in PostgreSQL.
    desk.page.evaluate(
        """() => { const real = window.fetch; window.fetch = function (input, init) {
          if (!String((input && input.url) || input).includes('/office/keys/')) return real.apply(this, arguments);
          window.fetch = real; return real.apply(this, arguments).then(() => { throw new TypeError('Failed to fetch'); }); }; }"""
    )
    form.locator(SUBMIT).click()
    desk.page.locator("#feedback.error", has_text="δεν μπορεί να εμφανιστεί ξανά").wait_for()
    assert "δοκιμάστε ξανά" not in desk.page.locator("#feedback").inner_text()
    after_first = int(stack.psql("SELECT count(*) FROM businesses_officekey WHERE revoked_at IS NULL"))
    assert after_first == before_live + 1
    form.locator(SUBMIT).click()
    desk.page.locator("#feedback.error", has_text="έχει ήδη εκτελεστεί").wait_for()
    after_retry = int(stack.psql("SELECT count(*) FROM businesses_officekey WHERE revoked_at IS NULL"))
    assert after_retry == before_live + 1, "retrying after a lost response must never create a second key"
