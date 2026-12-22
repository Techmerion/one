"""FOLDER-01..08: the client's folder has shelves: what the office sends, the bank folder, the
voice notes apart from the files, and what the client sent. The office's files download for 30 days and then leave
the server. The client asks for bank files in words or in one recording, and a person answers by adding the file: no
AI drafts a reply. A video or a picture is published only after a person watched it. Voice notes and ZIP files have
names people read."""

import io
import json
import uuid
import zipfile
from datetime import timedelta
from urllib.parse import unquote
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.utils import timezone
from core.tenancy import tenant_context
from apps.ai_jobs.models import AIJob
from apps.audit.services import lock_audit_chain
from apps.businesses.models import OfficeAlert
from apps.documents.models import Document
from apps.documents.services import FOLDER_DAYS, expire_folder, shelf
from apps.messaging.models import Message, Task
from apps.notifications.models import Notification
from apps.publishing.models import Submission
from apps.relay.models import Delivery
from apps.relay.services import delete_objects, envelope, sweep as relay_sweep
from tests.support.acts import flags, page, post, send, task_form
from tests.support.ceremony import JSON
from tests.support.content import Office, pictured_pdf, report, stored, wav
from tests.support.world import AFM

MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64  # the signature check reads "ftyp"; nothing plays


def html(cast, who, path):
    response = page(cast, who, path)
    assert response.status_code == 200, (path, response.status_code)
    return response.content.decode()


def office_file(cast, name="SYNTHETIC-letter.txt", kind="", raw=b"SYNTHETIC office file"):
    """A file the office published, as publish() leaves it."""
    return stored(cast.A, name, raw, published=True, source="staff", right="reports", kind=kind)


def aged(cast, days, *documents):
    """As if published `days` ago."""
    then = timezone.now() - timedelta(days=days)
    with tenant_context(cast.A.id):
        Document.objects.filter(id__in=[d.id for d in documents]).update(created_at=then, relay_from=then)


def ciphertext(tmp_path):
    return [p for p in (tmp_path / "ciphertext").rglob("*") if p.is_file()]


def saved_as(response):
    return unquote(response["Content-Disposition"].split("''", 1)[1])


# FOLDER-01: one shelf for each file, one page for each shelf ------------------------------------------------------


def test_each_file_is_on_one_shelf_and_each_shelf_has_its_page(cast):
    monthly = report(cast.A, title="SYNTHETIC Ισοζύγιο Σεπτεμβρίου").document
    bank = office_file(cast, "SYNTHETIC-bank-letter.txt", kind="bank")
    voice = stored(cast.A, "voice-note.wav", wav(), published=True, source="staff", right="documents")
    sent = stored(cast.A, "SYNTHETIC-invoice.txt", source="client", uploaded_by=cast.owner_a)
    assert [shelf(d) for d in (monthly, bank, voice, sent)] == ["folder", "bank", "voice", "sent"]
    marks = {
        "documents/": "SYNTHETIC Ισοζύγιο Σεπτεμβρίου",
        "documents/bank/": "SYNTHETIC-bank-letter.txt",
        "documents/voice/": f"documents/{voice.id}/view/",
        "documents/?from=you": "SYNTHETIC-invoice.txt",
    }
    shown = {path: html(cast, "owner_a", path) for path in marks}
    for path, mark in marks.items():
        assert [where for where, text in shown.items() if mark in text] == [path], mark


def test_the_bank_folder_pages_to_its_older_files(cast, monkeypatch):
    """The page showed its newest 200 files and no sign of more, with or without
    the folder's cursor, so an older file still on the server could not be reached. It pages now, as the folder."""
    import re
    import core.views

    monkeypatch.setattr(core.views, "BANK_PAGE", 3)
    files = [
        office_file(cast, f"SYNTHETIC-bank-{n}.txt", kind="bank", raw=f"SYNTHETIC {n}".encode())
        for n in range(7)
    ]
    for age, document in enumerate(reversed(files)):  # 6 is the newest, 0 the oldest
        aged(cast, age, document)

    def listed(text):
        return re.findall(r"SYNTHETIC-bank-(\d)\.txt", text)

    first = html(cast, "owner_a", "documents/bank/")
    assert sorted(set(listed(first)), reverse=True) == ["6", "5", "4"]
    assert f"?before={files[4].id}" in first and "Πίσω στα πρόσφατα" not in first
    assert "Λήψη όλων αυτής της σελίδας (ZIP)" in first
    second = html(cast, "owner_a", f"documents/bank/?before={files[4].id}")
    assert sorted(set(listed(second)), reverse=True) == ["3", "2", "1"]
    assert f"?before={files[1].id}" in second and "Πίσω στα πρόσφατα" in second
    last = html(cast, "owner_a", f"documents/bank/?before={files[1].id}")
    assert set(listed(last)) == {"0"} and "Παλαιότερα" not in last
    assert page(cast, "owner_a", f"documents/{files[0].id}/download/").status_code == 200


def test_the_bank_folder_is_for_those_who_read_reports(cast):
    assert page(cast, "helper", "documents/bank/").status_code in (403, 404)
    assert "documents/bank/" not in html(cast, "helper", "documents/")
    assert "documents/bank/" in html(cast, "rep", "documents/")


def test_the_office_adds_files_from_the_clients_folder(cast):
    assert "office/publish/#new" in html(cast, "admin", "documents/")
    bank = html(cast, "admin", "documents/bank/")
    assert "office/publish/?category=bank" in bank and 'id="message-form"' not in bank
    assert '<option value="bank" selected>' in html(cast, "admin", "office/publish/?category=bank")


# FOLDER-02: 30 days, and then the file leaves the server ------------------------------------------------------------


def test_the_folder_says_until_when_each_file_downloads(cast):
    fresh = report(cast.A, title="SYNTHETIC fresh").document
    closing = report(cast.A, title="SYNTHETIC closing").document
    aged(cast, FOLDER_DAYS - 3, closing)
    shown = html(cast, "owner_a", "documents/")
    until = timezone.localtime(fresh.created_at + timedelta(days=FOLDER_DAYS)).strftime("%d/%m/%Y")
    assert f"Διαθέσιμο έως {until}" in shown and "Λήγει σε 3 ημέρες" in shown


def test_the_office_files_leave_the_server_thirty_days_after_publication(cast, tmp_path):
    old, new = report(cast.A, title="SYNTHETIC old").document, report(cast.A, title="SYNTHETIC new").document
    bank = office_file(cast, kind="bank")
    sent = stored(cast.A, "SYNTHETIC-invoice.txt", source="client", uploaded_by=cast.owner_a)
    voice = stored(cast.A, "voice-note.wav", wav(), published=True, source="staff", right="documents")
    aged(cast, FOLDER_DAYS + 1, old, bank, sent, voice)
    aged(cast, FOLDER_DAYS - 1, new)
    with tenant_context(cast.A.id):
        lock_audit_chain()
        assert expire_folder() == 2
        gone = set(Document.objects.filter(purged_at__isnull=False).values_list("id", flat=True))
    assert gone == {
        old.id,
        bank.id,
    }  # the client's own file and a recording wait for the office archive (relay)
    assert cast.client("owner_a").get(cast.page(cast.A, f"documents/{old.id}/download/")).status_code == 410
    folder = html(cast, "owner_a", "documents/")
    assert "Έληξαν (1)" in folder and "SYNTHETIC new" in folder
    kept = len(ciphertext(tmp_path))
    delete_objects(
        cast.A.id, now=timezone.now() + timedelta(hours=2)
    )  # with RELAY_PURGE off, as in production
    with tenant_context(cast.A.id):
        deleted = set(Document.objects.filter(object_deleted_at__isnull=False).values_list("id", flat=True))
    assert deleted == {old.id, bank.id} and len(ciphertext(tmp_path)) == kept - 2


def test_a_report_whose_thirty_days_passed_goes_again_from_the_form(cast, jobs, monkeypatch):
    """The client asks again for a report whose file left the server, and the office sends the same file from
    the form, with the same title and period. That was answered with the old submission, its file gone, or stopped as
    a duplicate: it is a new delivery now, and sending it once more is answered with that delivery."""
    office = Office(cast, jobs, monkeypatch)
    raw, name = (
        f"AFM {cast.A.afm} period 2026-09 SYNTHETIC ισοζύγιο".encode(),
        f"{cast.A.afm}_2026-09_isozygio.txt",
    )

    def delivered():
        response = from_form(cast, raw, name)
        assert response.status_code == 201, response.content
        office.scan()
        office.check()
        approved = post(cast, "admin", f"office/publish/{response.json()['id']}/approve/", {})
        assert approved.status_code == 200, approved.content
        return submission(cast, response.json()["id"])

    first = delivered()
    then = timezone.now() - timedelta(days=FOLDER_DAYS + 1)
    with tenant_context(cast.A.id):
        Document.objects.filter(id=first.document_id).update(
            created_at=then, scanned_at=then, relay_from=then
        )
        lock_audit_chain()
        assert expire_folder() == 1
    again = delivered()
    assert (
        again.id != first.id and again.deliverable_id == first.deliverable_id and again.status == "published"
    )
    retry = from_form(cast, raw, name)
    assert retry.status_code == 200 and retry.json()["id"] == str(again.id)
    assert page(cast, "owner_a", f"documents/{again.document_id}/download/").status_code == 200
    assert page(cast, "owner_a", f"documents/{first.document_id}/download/").status_code == 410


def test_a_report_a_correction_overtook_goes_again_from_the_form_as_a_new_delivery(cast, jobs, monkeypatch):
    """Report A waited (or was still checked) when its correction B was published.
    A's file from the form again was answered with A's old entry, which «Έγκριση» refuses for ever. It is retired
    now, and the same file is a new delivery: B stays current until that one is approved, and sending it once more is
    answered with it."""
    from apps.publishing.models import Version

    office = Office(cast, jobs, monkeypatch)

    def sent(raw, title, expect=201):
        response = from_form(cast, raw, f"{cast.A.afm}_{period}_isozygio.txt", title=title, period=period)
        assert response.status_code == expect, response.content
        return response.json()["id"]

    def approve(item):
        return post(cast, "admin", f"office/publish/{item}/approve/", {})

    def current(title):
        with tenant_context(cast.A.id):
            return Version.objects.get(deliverable__title=title, status="published").document_id

    # A ready before B is published, or A's checks ending after it; each in its own month, where it stands alone.
    for late, period in ((False, "2026-09"), (True, "2026-08")):
        title = f"SYNTHETIC ισοζύγιο {'late' if late else 'ready'}"
        raw_a = f"AFM {cast.A.afm} period {period} SYNTHETIC {title} πρώτη".encode()
        raw_b = f"AFM {cast.A.afm} period {period} SYNTHETIC {title} διορθωμένη".encode()
        a, b = sent(raw_a, title), sent(raw_b, title)
        if late:
            jobs.waiting.reverse()  # B is scanned, and so checked, first
        office.scan()
        office.check()
        if not late:
            office.check()
            assert submission(cast, a).status == "ready"
        assert approve(b).status_code == 200
        if late:
            office.check()
        assert submission(cast, a).status == "superseded" and approve(a).status_code == 409
        if not late:  # one overtaken before such entries were retired: still «έτοιμο», and refused
            with tenant_context(cast.A.id):
                Submission.objects.filter(id=a).update(status="ready")
        back = sent(raw_a, title)
        assert back not in (a, b) and submission(cast, a).status == "superseded"
        assert sent(raw_a, title, expect=200) == back  # sent once more: the same new delivery
        assert current(title) == submission(cast, b).document_id  # B until the way back is approved
        office.scan()
        office.check()
        restored = submission(cast, back)
        assert restored.status == "ready", restored.script_checks
        assert approve(back).status_code == 200
        assert current(title) == restored.document_id
        assert sent(raw_a, title, expect=200) == back


def test_overtaken_pending_and_human_review_only_files_retire_without_alert_and_allow_resend(
    cast, jobs, monkeypatch
):
    """A correction published while an earlier image-only PDF or media submission was still
    pending. Resending the earlier file must allocate a new delivery (not return the old ID), and the delayed scan of
    the overtaken submission must mark it superseded without raising a publication_review alert."""
    from apps.businesses.models import OfficeAlert
    from apps.notifications.models import Notification
    from apps.publishing.models import Version
    from tests.support.content import pictured_pdf

    office = Office(cast, jobs, monkeypatch)

    def approve(item, review=False):
        data = {"rendered_review": "1", "note": "SYNTHETIC reviewed"} if review else {}
        return post(cast, "admin", f"office/publish/{item}/approve/", data)

    for label, period, raw_a, fname_a in (  # each in its own month, where it stands alone
        ("media", "2026-09", b"\x89PNG\r\n\x1a\nsynthetic image", f"{cast.A.afm}_2026-09_photo.png"),
        ("scanned", "2026-08", pictured_pdf(), f"{cast.A.afm}_2026-08_scan.pdf"),
    ):
        title = f"SYNTHETIC overtaken {label}"
        raw_b = f"AFM {cast.A.afm} period {period} SYNTHETIC {title} correction".encode()
        resp_a = from_form(cast, raw_a, fname_a, title=title, period=period)
        assert resp_a.status_code == 201, resp_a.content
        a = resp_a.json()["id"]
        # Hold A's scan job while B is uploaded, scanned, checked and published.
        held_a = jobs.waiting.pop()
        resp_b = from_form(cast, raw_b, f"{cast.A.afm}_{period}_corr.txt", title=title, period=period)
        assert resp_b.status_code == 201, resp_b.content
        b = resp_b.json()["id"]
        office.scan()
        office.check()
        assert approve(b).status_code == 200
        # While A is still pending (received), resending A must allocate a fresh delivery, not return A's old ID.
        resend = from_form(cast, raw_a, fname_a, title=title, period=period)
        assert resend.status_code == 201, resend.content
        back = resend.json()["id"]
        assert back != a and back != b
        # Now finish A's delayed scan: it must retire as superseded with zero review alert or notification.
        held_task, _lock, held_kwargs = held_a
        held_task(**held_kwargs)
        assert submission(cast, a).status == "superseded"
        assert approve(a, review=True).status_code == 409
        with tenant_context(cast.A.id):
            assert not OfficeAlert.objects.filter(subject_id=a, kind="publication_review").exists()
            assert not Notification.objects.filter(event_key=f"publication-review:{a}").exists()
        # And the intentional resend completes scanning into ready (not blocked as duplicate) and can be approved.
        office.scan()
        restored = submission(cast, back)
        assert restored.status == "ready", restored.script_checks
        assert approve(back, review=True).status_code == 200
        with tenant_context(cast.A.id):
            assert (
                Version.objects.get(deliverable__title=title, status="published").document_id
                == restored.document_id
            )

    # Also cover an overtaken text submission still in awaiting_ai: resending A allocates a fresh delivery without
    # false duplicate refusal against the overtaken awaiting_ai entry.
    title = "SYNTHETIC overtaken awaiting_ai"
    raw_a = f"AFM {cast.A.afm} period 2026-07 SYNTHETIC {title} first".encode()
    raw_b = f"AFM {cast.A.afm} period 2026-07 SYNTHETIC {title} second".encode()
    a = from_form(cast, raw_a, f"{cast.A.afm}_2026-07_a.txt", title=title, period="2026-07").json()["id"]
    office.scan()  # A is now awaiting_ai
    b = from_form(cast, raw_b, f"{cast.A.afm}_2026-07_b.txt", title=title, period="2026-07").json()["id"]
    office.scan()
    with tenant_context(cast.A.id):
        AIJob.objects.filter(subject_id=b).update(created_at=timezone.now() - timedelta(minutes=5))
    office.check()  # checks B first, leaving A in awaiting_ai
    assert approve(b).status_code == 200
    assert submission(cast, a).status == "awaiting_ai"
    resend = from_form(cast, raw_a, f"{cast.A.afm}_2026-07_a.txt", title=title, period="2026-07")
    assert resend.status_code == 201 and resend.json()["id"] not in (a, b)
    office.scan()
    assert submission(cast, resend.json()["id"]).status == "awaiting_ai", submission(
        cast, resend.json()["id"]
    ).script_checks


def test_a_withdrawn_correction_never_brings_back_the_report_it_replaced(cast, jobs, monkeypatch, scanner):
    """The office withdrew a correction while the file it had corrected was still in its
    checks (its AI check late, or its scan waiting for the scanner). That older file then passed and was published in
    the correction's place, and the client was told of a new report. The order of the two holds through the
    withdrawal: the older file ends as superseded, quietly, and sending it again is still the way back to it."""
    from apps.documents.tasks import scan_document
    from tests.support.content import Model

    office = Office(cast, jobs, monkeypatch, auto=True)

    def send(words, ref):
        return office.send(
            f"AFM {cast.A.afm} period 2026-09 SYNTHETIC {words}".encode(),
            source_ref=ref,
            title="SYNTHETIC έκθεση",
        )

    def latest():
        return page(cast, "owner_a", "").context["latest"]

    def told(prefix="publication"):
        with tenant_context(cast.A.id):
            return Notification.objects.filter(event_key__startswith=prefix + ":").count()

    def withdraw(item):
        note = {"note": "SYNTHETIC λάθος αρχείο"}
        version = submission(cast, item).version_id
        assert post(cast, "admin", f"office/versions/{version}/withdraw/", note).status_code == 200

    def quiet(item):
        with tenant_context(cast.A.id):
            return not (
                OfficeAlert.objects.filter(subject_id=item).exists()
                or Notification.objects.filter(event_key__endswith=f":{item}").exists()
            )

    # The older file's AI check ends after the correction was published and withdrawn.
    first, corrected = send("first", "late-check"), send("corrected", "late-check")
    jobs.waiting.reverse()  # the correction is scanned and checked first
    office.scan(), office.check()
    assert (submission(cast, first).status, submission(cast, corrected).status) == (
        "awaiting_ai",
        "published",
    )
    withdraw(corrected)
    before = told()
    assert latest() is None
    office.check()
    assert submission(cast, first).status == "superseded" and latest() is None
    assert told() == before and quiet(first)

    # The older file's scan waited for the scanner all that time.
    scanner.mode = "down"
    first = send("first, unscanned", "late-scan")
    office.scan()
    waiting = submission(cast, first)
    assert (waiting.status, waiting.document.scan_state) == ("received", "quarantined")
    scanner.mode = "ok"
    corrected = send("corrected, scanned", "late-scan")
    office.scan(), office.check()
    assert submission(cast, corrected).status == "published"
    withdraw(corrected)
    before = told()
    scan_document(business_id=str(cast.A.id), document_id=str(waiting.document_id))
    office.check()
    assert submission(cast, first).status == "superseded" and latest() is None
    assert told() == before and quiet(first)

    # A late check that fails on a file a later one overtook is nobody's to look at: no alert, no notice.
    first, corrected = send("first, to fail", "late-failure"), send("corrected, to stay", "late-failure")
    jobs.waiting.reverse()
    office.scan(), office.check()
    assert (submission(cast, first).status, submission(cast, corrected).status) == (
        "awaiting_ai",
        "published",
    )
    wrong = {"afm": "094000009", "period": "2026-09", "evidence": "SYNTHETIC", "conflicts": []}
    office.check(Model(afm=wrong))
    assert submission(cast, first).status == "superseded" and quiet(first)
    assert latest().document_id == submission(cast, corrected).document_id

    # The older file sent again is a new delivery, and the current report from then on.
    again = send("first", "late-check")
    office.scan(), office.check()
    back = submission(cast, again)
    assert back.status == "published" and latest().document_id != submission(cast, corrected).document_id
    with tenant_context(cast.A.id):
        from apps.publishing.models import Version

        assert (
            Version.objects.get(deliverable=back.deliverable, status="published").document_id
            == back.document_id
        )


def test_reports_received_in_one_instant_or_under_a_clock_set_back_keep_their_order(cast, jobs, monkeypatch):
    """The reports of a deliverable were ordered by the time each was received. Two
    received in the same instant, or the second under a clock set a second back, were in no order or in the wrong
    one, and the older file's late check was published over the correction. Each delivery takes the client's next
    number under the client's lock, and that number orders them, whatever the clock says."""
    office = Office(cast, jobs, monkeypatch, auto=True)
    for case, shift in (("same-instant", timedelta(0)), ("clock-back", timedelta(seconds=-1))):
        first, corrected = (
            office.send(
                f"AFM {cast.A.afm} period 2026-09 SYNTHETIC {words} {case}".encode(),
                source_ref=case,
                title="SYNTHETIC έκθεση",
            )
            for words in ("first", "corrected")
        )
        with tenant_context(cast.A.id):
            at = Submission.objects.get(id=first).created_at
            Submission.objects.filter(id=corrected).update(created_at=at + shift)
            numbers = dict(Submission.objects.filter(id__in=[first, corrected]).values_list("id", "sequence"))
        assert numbers[uuid.UUID(first)] < numbers[uuid.UUID(corrected)]
        jobs.waiting.reverse()  # the correction is scanned and checked first
        office.scan(), office.check()
        assert (submission(cast, first).status, submission(cast, corrected).status) == (
            "awaiting_ai",
            "published",
        )
        office.check()  # the older file's check ends late
        assert submission(cast, first).status == "superseded", case
        with tenant_context(cast.A.id):
            assert Submission.objects.get(id=corrected).version.status == "published", case
        assert page(cast, "owner_a", "").context["latest"].id == submission(cast, corrected).version_id
    with tenant_context(cast.A.id):
        # One running number for the client's deliveries, in the order they came.
        order = list(Submission.objects.order_by("sequence").values_list("sequence", flat=True))
        assert order == list(range(1, len(order) + 1))


def test_a_later_file_the_checks_stopped_displaces_no_report(cast, jobs, monkeypatch):
    """F7's other side: only a later report that was published orders the earlier ones. A later file that never
    passed its checks leaves the one before it free to be published."""
    office = Office(cast, jobs, monkeypatch, auto=True)

    def send(afm, words):
        return office.send(
            f"AFM {afm} period 2026-09 SYNTHETIC {words}".encode(),
            source_ref="stopped-later",
            title="SYNTHETIC έκθεση",
        )

    first, stopped = send(cast.A.afm, "first"), send(AFM["B"], "of another client")
    jobs.waiting.reverse()  # the later file is scanned first, and its checks stop it
    office.scan(), office.check()
    assert (submission(cast, first).status, submission(cast, stopped).status) == ("published", "exception")
    assert page(cast, "owner_a", "").context["latest"].document_id == submission(cast, first).document_id


def test_a_report_also_goes_to_the_bank_folder_but_not_twice_to_one_shelf(cast, jobs, monkeypatch):
    """The bank asks for a report the client already has, and the office puts the same file in the bank
    folder. The duplicate check looked at every shelf; it looks at the file's own shelf now, so the same file twice on
    one shelf is still stopped."""
    office = Office(cast, jobs, monkeypatch, auto=True)
    raw = f"AFM {cast.A.afm} period 2026-09 SYNTHETIC καταστάσεις".encode()
    assert office.through(raw, name="statements-2026-09.txt").status == "published"
    bank = office.through(
        raw, name="statements-2026-09.txt", category="bank", title="SYNTHETIC για την τράπεζα"
    )
    assert (bank.status, bank.document.kind) == ("published", "bank"), bank.script_checks
    twice = office.through(
        raw, name="statements-2026-09.txt", category="bank", title="SYNTHETIC ξανά για την τράπεζα"
    )
    assert twice.script_checks["errors"] == ["duplicate"]


def test_a_corrected_report_shows_once_and_its_older_version_opens_from_its_history(cast, jobs, monkeypatch):
    """After a correction the folder and the bank folder listed both versions, each as a current file. Only
    the newest shows, marked «Έκδοση 2» with a link to its history, from which the older one still opens."""
    office = Office(cast, jobs, monkeypatch, auto=True)
    for path, extra in (("documents/", {}), ("documents/bank/", {"category": "bank"})):
        same = {"source_ref": "synthetic-" + uuid.uuid4().hex[:8], **extra}
        first = office.through(f"AFM {cast.A.afm} period 2026-09 SYNTHETIC {path} first".encode(), **same)
        second = office.through(
            f"AFM {cast.A.afm} period 2026-09 SYNTHETIC {path} corrected".encode(), **same
        )
        assert (first.status, second.status) == ("published", "published"), (
            first.script_checks,
            second.script_checks,
        )
        shown = html(cast, "owner_a", path)
        assert (
            f"documents/{second.document_id}/" in shown and f"documents/{first.document_id}/" not in shown
        ), path
        assert f'<a href="/b/{cast.A.id}/numbers/{second.version_id}/#history">Έκδοση 2</a>' in shown, path
        assert f'href="/b/{cast.A.id}/numbers/{first.version_id}/"' in html(
            cast, "owner_a", f"numbers/{second.version_id}/"
        )
        assert "Παλαιότερη έκδοση" in html(cast, "owner_a", f"numbers/{first.version_id}/")
        assert page(cast, "owner_a", f"documents/{first.document_id}/download/").status_code == 200
        # A page opened before the correction still offers the older file; its ZIP refuses it.
        stale = post(
            cast,
            "owner_a",
            "documents/bank-pack/",
            {"ids": [str(first.document_id)], **({"shelf": "bank"} if extra else {})},
        )
        assert (stale.status_code, stale.json()["error"]) == (409, "document_corrected"), stale.content


def test_the_video_of_a_corrected_report_leaves_the_folder_with_it(cast, jobs, monkeypatch):
    """The older report left the folder, its video stayed there as a current file and counted as one
    nobody opened."""
    from apps.documents.unopened import files
    from apps.publishing.models import Version
    from tests.rules.test_unopened import video_of

    office = Office(cast, jobs, monkeypatch, auto=True)
    same = {"source_ref": "synthetic-video"}
    first = office.through(f"AFM {cast.A.afm} period 2026-09 SYNTHETIC video first".encode(), **same)
    with tenant_context(cast.A.id):
        video = video_of(cast.A, Version.objects.get(id=first.version_id))
    assert f"documents/{video.id}/" in html(cast, "owner_a", "documents/")
    office.through(f"AFM {cast.A.afm} period 2026-09 SYNTHETIC video corrected".encode(), **same)
    assert f"documents/{video.id}/" not in html(cast, "owner_a", "documents/")
    with tenant_context(cast.A.id):
        assert video.id not in {item.id for item in files()}


def test_a_file_a_pending_approval_needs_stays_past_its_thirty_days(cast):
    document = report(cast.A, title="SYNTHETIC to approve").document
    asked = post(
        cast,
        "admin",
        "approvals/create/",
        {
            "approver": cast.owner_a.pk,
            "kind": "office_prepared",
            "title": "SYNTHETIC",
            "description": "SYNTHETIC",
            "document_id": str(document.id),
        },
    )
    assert asked.status_code == 201, asked.content
    aged(cast, FOLDER_DAYS + 5, document)
    with tenant_context(cast.A.id):
        lock_audit_chain()
        assert expire_folder() == 0


def test_a_draft_or_a_job_about_an_office_file_does_not_keep_it_past_its_thirty_days(cast):
    """A draft reply left in review that cited the file, or an AI job about it, kept the file for as long as it
    waited. Day 30 ends that work, as the relay's sweep does; a pending approval still keeps its file (above)."""
    from apps.messaging.models import DraftReply

    document = report(cast.A, title="SYNTHETIC cited").document
    question = send(cast, "owner_a", "SYNTHETIC question")
    with tenant_context(cast.A.id):
        draft = DraftReply.objects.create(
            message_id=question,
            body_enc=b"SYNTHETIC draft",
            status="review",
            source_snapshot={str(document.id): document.sha256},
        )
        job = AIJob.objects.create(
            kind="narrate",
            subject_kind="document",
            subject_id=document.id,
            status="queued",
            input_enc=b"SYNTHETIC input",
        )
    aged(cast, FOLDER_DAYS + 1, document)
    with tenant_context(cast.A.id):
        lock_audit_chain()
        assert expire_folder() == 1
        assert Document.objects.get(id=document.id).purged_at is not None
        draft, job = DraftReply.objects.get(id=draft.id), AIJob.objects.get(id=job.id)
    assert (draft.status, bytes(draft.body_enc)) == ("expired", b"")
    assert (job.status, job.error_code) == ("stale", "relay_deadline")


def test_a_narration_a_newer_one_replaced_leaves_with_its_report(cast):
    """Once a newer narration of a report was approved, the one it replaced was no report's narration any
    more, on no shelf the thirty days count, and stayed on the server for good. It leaves with its report."""
    version = report(cast.A, title="SYNTHETIC narrated")
    narrations = []
    for _ in range(2):  # the office asked again for a better one and approved it
        media = stored(cast.A, "narration.wav", wav(), source="worker", published=False, right="reports")
        with tenant_context(cast.A.id):
            job = AIJob.objects.create(
                kind="narrate",
                subject_kind="version",
                subject_id=version.id,
                status="review",
                output_document=media,
            )
        approved = post(cast, "admin", f"office/jobs/{job.id}/approve-media/")
        assert approved.status_code == 200, approved.content
        narrations.append(media)
    older, newer = narrations
    aged(cast, FOLDER_DAYS + 1, version.document, older, newer)
    with tenant_context(cast.A.id):
        lock_audit_chain()
        assert expire_folder() == 3
        assert all(Document.objects.get(id=d.id).purged_at for d in (version.document, older, newer))


def test_a_report_whose_file_left_keeps_no_words_and_its_page_says_so(cast, jobs, monkeypatch):
    """Once a report's file left the server its page still answered with its summary, and its change note, its
    narration script and the details sent with it stayed. They leave with the file; what names the submission stays,
    so the same call again is still answered with it."""
    from apps.publishing.models import Version
    from core.runtime import decrypt_text

    office = Office(cast, jobs, monkeypatch, auto=True)
    raw = f"AFM {cast.A.afm} period 2026-09 SYNTHETIC words".encode()
    words = "SYNTHETIC-words"
    same = {
        "idempotency_key": words,
        "source_ref": words,
        "summary": "SYNTHETIC summary",
        "change_note": "SYNTHETIC change",
    }
    item = office.through(raw, **same)
    assert item.status == "published", item.script_checks
    assert page(cast, "owner_a", f"numbers/{item.version_id}/").status_code == 200
    then = timezone.now() - timedelta(days=FOLDER_DAYS + 1)
    with tenant_context(cast.A.id):
        Version.objects.filter(id=item.version_id).update(script_enc=b"SYNTHETIC script")
        Document.objects.filter(id=item.document_id).update(created_at=then, scanned_at=then, relay_from=then)
        lock_audit_chain()
        assert expire_folder() == 1
        version = Version.objects.get(id=item.version_id)
        kept = json.loads(
            decrypt_text(Submission.objects.get(id=item.id).metadata_enc, "submission", cast.A.id, item.id)
        )
    assert (bytes(version.summary_enc), bytes(version.change_note_enc), bytes(version.script_enc)) == (
        b"",
        b"",
        b"",
    )
    assert "summary" not in kept and "change_note" not in kept and kept["sha256"] == item.expected_sha256
    gone = page(
        cast, "owner_a", f"numbers/{item.version_id}/"
    )  # said in words on the page, not as a JSON object
    assert gone.status_code == 410 and gone["Content-Type"].startswith(
        "text/html"
    )  # a page with its title (e2e axe)
    assert (
        "Αντίγραφο κρατά το γραφείο" in gone.content.decode()
        and "<title>Δεν υπάρχει πια" in gone.content.decode()
    )
    assert f"numbers/{item.version_id}/" not in page(cast, "owner_a", "numbers/").content.decode()
    assert office.send(raw, expect=200, **same) == str(item.id)


def test_the_bank_folders_zip_needs_only_what_its_page_needs(cast):
    """The bank folder is for those who read reports, yet its ZIP also asked for the documents right."""
    from apps.businesses.models import Membership

    bank = office_file(cast, "SYNTHETIC-bank.txt", kind="bank")
    with tenant_context(cast.A.id):
        member = Membership.objects.get(person=cast.rep)
        Membership.objects.filter(id=member.id).update(rights=[r for r in member.rights if r != "documents"])
    assert page(cast, "rep", "documents/bank/").status_code == 200
    pack = post(cast, "rep", "documents/bank-pack/", {"ids": [str(bank.id)], "shelf": "bank"})
    assert pack.status_code == 200, pack.content
    assert post(cast, "rep", "documents/bank-pack/", {"ids": [str(bank.id)]}).status_code in (403, 404)


def test_a_clients_upload_returns_to_what_they_sent(cast):
    """The answer led to the office's files, not to «Όσα στείλατε», where the file is."""
    sent = cast.client("owner_a").post(
        cast.page(cast.A, "documents/upload/"),
        {"file": SimpleUploadedFile("SYNTHETIC-invoice.txt", b"SYNTHETIC invoice")},
        headers=JSON,
    )
    assert sent.status_code == 201 and sent.json()["redirect"] == f"/b/{cast.A.id}/documents/?from=you"


def test_the_sweep_expires_the_folder_with_the_relay_switch_off(cast, settings):
    settings.RELAY_PURGE = False
    old = report(cast.A, title="SYNTHETIC old").document
    aged(cast, FOLDER_DAYS + 1, old)
    call_command("sweep", business=[str(cast.A.id)], stdout=io.StringIO(), stderr=io.StringIO())
    with tenant_context(cast.A.id):
        assert Document.objects.get(id=old.id).purged_at is not None


def test_the_sweep_takes_the_lock_again_for_each_batch_of_a_backlog(cast, settings, monkeypatch):
    """Three office files past their 30 days with a batch of one: the sweep's pass over the client is three short
    transactions, each with the business lock, and all three files are gone at its end."""
    from apps.businesses.management.commands import sweep as command
    from apps.relay import services

    settings.RELAY_PURGE = False
    monkeypatch.setattr(services, "RETENTION_BATCH", 1)
    locks = []
    monkeypatch.setattr(command, "lock_audit_chain", lambda: locks.append(1) or lock_audit_chain())
    old = [report(cast.A, title=f"SYNTHETIC old {n}").document for n in range(3)]
    for n, document in enumerate(old):
        aged(cast, FOLDER_DAYS + 3 - n, document)
    errors = io.StringIO()
    call_command("sweep", business=[str(cast.A.id)], stdout=io.StringIO(), stderr=errors)
    assert errors.getvalue() == "" and len(locks) == 3
    with tenant_context(cast.A.id):
        assert Document.objects.filter(id__in=[d.id for d in old], purged_at__isnull=False).count() == 3


def test_the_relay_leaves_the_office_files_to_their_thirty_days(cast, settings):
    """With RELAY_PURGE on, a client's file the office archive holds goes after its 30 days; an office file is left to
    the folder's own 30 days (expire_folder), archived or not."""
    settings.RELAY_PURGE = True
    folder = report(cast.A, title="SYNTHETIC").document
    sent = stored(cast.A, "SYNTHETIC-invoice.txt", source="client", uploaded_by=cast.owner_a)
    with tenant_context(cast.A.id):
        lock_audit_chain()
        for row in Document.objects.filter(id__in=[folder.id, sent.id]):
            Delivery.objects.create(
                business_id=cast.A.id,
                kind="file",
                item_id=row.id,
                sha256=envelope("file", row)[1],
                device_id=None,
                delivered_at=timezone.now(),
            )
        relay_sweep(now=timezone.now() + timedelta(days=FOLDER_DAYS + 1))
        purged = {d.id: d.purged_at is not None for d in Document.objects.filter(id__in=[folder.id, sent.id])}
    assert purged == {folder.id: False, sent.id: True}


# FOLDER-03: a bank request is read by a person, never answered by itself ------------------------------------------


def ask(cast, who="owner_a", body="SYNTHETIC φορολογική ενημερότητα για δάνειο", file=None):
    client = cast.client(who)
    client.raise_request_exception = False
    return client.post(
        cast.page(cast.A, "documents/bank/ask/"),
        {"body": body, **({"file": file} if file else {})},
        headers=JSON,
    )


def test_a_bank_request_reaches_the_office_as_a_task_and_nothing_answers_it_by_itself(cast):
    plain = send(
        cast, "owner_a", "SYNTHETIC a question"
    )  # an ordinary question gets an AI draft for the office
    response = ask(cast)
    assert response.status_code == 201, response.content
    with tenant_context(cast.A.id):
        message = Message.objects.get(id=response.json()["id"])
        task = Task.objects.get(message=message)
        drafted = set(AIJob.objects.filter(kind="draft_reply").values_list("subject_id", flat=True))
        told = {
            n.recipient_id: n.action_text
            for n in Notification.objects.filter(event_key=f"message:{message.id}", channel="inapp")
        }
    assert (message.channel, message.direction, message.audience_rights) == ("bank", "in", ["reports"])
    assert task.title == "Αίτημα για τον τραπεζικό φάκελο"
    assert drafted == {uuid.UUID(plain)}
    assert set(told) == {cast.admin.pk, cast.clerk.pk} and all("τραπεζικό φάκελο" in t for t in told.values())
    shown = html(cast, "owner_a", "documents/bank/")
    assert "SYNTHETIC φορολογική ενημερότητα για δάνειο" in shown and "Στάλθηκε" in shown
    assert post(cast, "admin", f"messages/{message.id}/read/").status_code == 200
    assert "Το είδε το γραφείο" in html(cast, "owner_a", "documents/bank/")
    closed = post(
        cast,
        "admin",
        f"office/tasks/{task.id}/assign/",
        task_form(cast, task, owner=cast.admin.pk, status="closed"),
    )
    assert closed.status_code == 200, closed.content
    assert "Ολοκληρώθηκε" in html(cast, "owner_a", "documents/bank/")


def test_a_bank_request_takes_words_or_one_recording_and_nothing_else(cast):
    voice = ask(cast, body="", file=SimpleUploadedFile("Φωνητικό 2026-10-19 14.05.wav", wav()))
    assert voice.status_code == 201, voice.content
    with tenant_context(cast.A.id):
        message = Message.objects.select_related("document").get(id=voice.json()["id"])
        title = Task.objects.get(message=message).title
    assert (message.document.right, message.document.source) == ("reports", "client")
    assert title == "Φωνητικό αίτημα για τον τραπεζικό φάκελο"
    other = ask(cast, body="", file=SimpleUploadedFile("SYNTHETIC.txt", b"SYNTHETIC text"))
    assert (other.status_code, other.json()["error"]) == (400, "bank_request_words_or_voice")
    assert ask(cast, body="   ").status_code == 400


def test_only_the_clients_people_with_reports_ask_and_never_while_paused(cast):
    assert ask(cast, "admin").status_code == 403
    assert ask(cast, "helper").status_code in (403, 404)
    flags(cast, read_only=True)
    assert ask(cast, "owner_a").status_code == 423


# FOLDER-04: a video or a picture waits for a person -----------------------------------------------------------------


def from_form(cast, raw, name, who="admin", **fields):
    data = {
        "file": SimpleUploadedFile(name, raw),
        "title": "SYNTHETIC Πώς διαβάζετε το ισοζύγιο",
        "period": "2026-09",
        "category": "report",
        **fields,
    }
    client = cast.client(who)
    client.raise_request_exception = False
    return client.post(cast.page(cast.A, "office/publish/upload/"), data, headers=JSON)


def submission(cast, item):
    with tenant_context(cast.A.id):
        return Submission.objects.select_related("document", "deliverable").get(id=item)


def test_a_video_is_published_only_after_a_person_watched_it(cast, jobs):
    response = from_form(cast, MP4, "odigos.mp4")  # no AFM or period in its name: the person checks it
    assert response.status_code == 201, response.content
    jobs.run()
    item = submission(cast, response.json()["id"])
    assert (item.status, item.ai_checks, item.script_checks["review_required"]) == (
        "ready",
        {"skipped": "media"},
        ["media_review"],
    )
    with tenant_context(cast.A.id):
        assert not AIJob.objects.filter(kind="publication_check").exists()
        assert OfficeAlert.objects.filter(kind="publication_review", subject_id=item.id).exists()
    shown = html(cast, "admin", f"office/publish/{item.id}/")
    assert "<video" in shown and "δείτε το ολόκληρο" in shown
    unwatched = post(cast, "admin", f"office/publish/{item.id}/approve/", {"note": "SYNTHETIC"})
    assert (unwatched.status_code, unwatched.json()["error"]) == (409, "rendered_review_required")
    watched = post(
        cast,
        "admin",
        f"office/publish/{item.id}/approve/",
        {"note": "Το είδα ολόκληρο.", "rendered_review": "true"},
    )
    assert watched.status_code == 200, watched.content
    folder = html(cast, "owner_a", "documents/")
    assert "SYNTHETIC Πώς διαβάζετε το ισοζύγιο" in folder and ">MP4<" in folder


def test_a_pdf_that_is_a_picture_needs_client_and_period_in_its_name_then_a_person(cast, jobs):
    unnamed = from_form(
        cast, pictured_pdf(), "ΑΠΔ ΠΕΛΑΤΗ.pdf"
    )  # nothing to read: the name is the only evidence
    assert unnamed.status_code == 201, unnamed.content
    jobs.run()
    item = submission(cast, unnamed.json()["id"])
    assert item.status == "exception" and {"afm_missing", "period_missing"} <= set(
        item.script_checks["errors"]
    )
    named = from_form(cast, pictured_pdf(0x81), f"{cast.A.afm}_2026-09_ΑΠΔ.pdf")
    assert named.status_code == 201, named.content
    jobs.run()
    item = submission(cast, named.json()["id"])
    assert (item.status, item.ai_checks, item.script_checks["review_required"]) == (
        "ready",
        {"skipped": "scanned"},
        ["scanned_review"],
    )
    with tenant_context(cast.A.id):
        assert not AIJob.objects.filter(kind="publication_check").exists()
        assert OfficeAlert.objects.filter(kind="publication_review", subject_id=item.id).exists()
    unread = post(cast, "admin", f"office/publish/{item.id}/approve/", {"note": "SYNTHETIC"})
    assert (unread.status_code, unread.json()["error"]) == (409, "rendered_review_required")
    read = post(
        cast,
        "admin",
        f"office/publish/{item.id}/approve/",
        {"note": "Το διάβασα ολόκληρο.", "rendered_review": "true"},
    )
    assert read.status_code == 200, read.content


def test_a_pdf_that_is_a_picture_is_read_by_ocr_for_the_checks_and_the_ai_and_still_a_person(
    cast, jobs, monkeypatch
):
    from apps.publishing import extraction

    receipt = f"ΑΝΤΙΓΡΑΦΟ ΑΠΟΔΕΙΚΤΙΚΟΥ ΥΠΟΒΟΛΗΣ\nΑ.Φ.Μ. : {cast.A.afm}\nΣΕΠΤΕΜΒΡΙΟΣ 2026\nΚαταβλητέες Εισφορές 1.234,56"
    monkeypatch.setattr(extraction, "ocr_text", lambda raw: receipt)
    unnamed = from_form(
        cast, pictured_pdf(0x82), "ΑΠΔ ΠΕΛΑΤΗ.pdf"
    )  # the name gives nothing: the picture does
    assert unnamed.status_code == 201, unnamed.content
    jobs.run()
    item = submission(cast, unnamed.json()["id"])
    assert (item.status, item.script_checks["errors"], item.script_checks["review_required"]) == (
        "awaiting_ai",
        [],
        ["ocr_review"],
    )
    with tenant_context(cast.A.id):
        assert AIJob.objects.filter(kind="publication_check", subject_id=item.id).exists()
    assert receipt in extraction.extract_text(
        pictured_pdf(0x82), "application/pdf"
    )  # what the AI worker reads


def test_a_video_from_the_office_automation_is_never_published_on_its_own(cast, jobs, monkeypatch):
    item = Office(cast, jobs, monkeypatch, auto=True).through(MP4, name="video-2026-09.mp4")
    assert (item.status, item.version_id) == ("ready", None)


def test_a_video_named_for_another_client_stops_and_a_recording_is_no_deliverable(cast, jobs):
    stopped = from_form(cast, MP4 + b"1", f"{AFM['B']}_2026-09_video.mp4")
    assert stopped.status_code == 201, stopped.content
    jobs.run()
    item = submission(cast, stopped.json()["id"])
    assert item.status == "exception" and "afm_mismatch" in item.script_checks["errors"]
    voice = from_form(cast, wav(), "voice.wav")
    assert (voice.status_code, voice.json()["error"]) == (409, "voice_notes_go_in_messages")


# FOLDER-05: «Τραπεζικός φάκελος» from the office -------------------------------------------------------------------


def test_a_bank_file_goes_to_the_bank_folder_and_its_notice_leads_there(cast, jobs, monkeypatch):
    item = Office(cast, jobs, monkeypatch, auto=True).through(
        f"AFM {cast.A.afm} period 2026-09 SYNTHETIC βεβαίωση".encode(),
        name="bank-2026-09.txt",
        category="bank",
        title="SYNTHETIC Βεβαίωση για την τράπεζα",
    )
    assert item.status == "published", item.script_checks
    assert (item.document.kind, item.deliverable.category) == ("bank", "bank")
    with tenant_context(cast.A.id):
        paths = set(
            Notification.objects.filter(event_key=f"publication:{item.version_id}").values_list(
                "path", flat=True
            )
        )
    assert paths == {cast.page(cast.A, "documents/bank/")}
    assert "SYNTHETIC Βεβαίωση για την τράπεζα" in html(cast, "owner_a", "documents/bank/")
    assert "SYNTHETIC Βεβαίωση για την τράπεζα" not in html(cast, "owner_a", "documents/")


def test_a_web_page_in_the_bank_folder_is_announced_to_be_read(cast, jobs, monkeypatch):
    """The bank folder's notice said to download a web page, which the app never gives as a file."""
    item = Office(cast, jobs, monkeypatch, auto=True).through(
        f"<html><body><p>AFM {cast.A.afm} period 2026-09 SYNTHETIC</p></body></html>".encode(),
        name="bank-2026-09.html",
        category="bank",
        title="SYNTHETIC σελίδα για την τράπεζα",
    )
    if item.status == "ready":  # a page a person looks at before it goes
        approved = post(
            cast,
            "admin",
            f"office/publish/{item.id}/approve/",
            {"note": "Τη διάβασα.", "rendered_review": "true"},
        )
        assert approved.status_code == 200, approved.content
    with tenant_context(cast.A.id):
        said = set(
            Notification.objects.filter(event_key__startswith="publication:").values_list(
                "action_text", flat=True
            )
        )
    assert said == {"Νέα σελίδα στον τραπεζικό σας φάκελο. Διαβάστε τη μέσα σε 30 ημέρες."}


def test_the_form_sends_a_bank_file_to_the_bank_folder(cast):
    response = from_form(
        cast,
        f"ΑΦΜ: {cast.A.afm}\nΠερίοδος 2026-09".encode(),
        f"{cast.A.afm}_2026-09_bebaiosi.txt",
        category="bank",
    )
    assert response.status_code == 201, response.content
    item = submission(cast, response.json()["id"])
    assert (item.document.kind, item.deliverable.category, item.deliverable.right) == (
        "bank",
        "bank",
        "reports",
    )


# FOLDER-06: names people read -------------------------------------------------------------------------------------


def test_the_zip_names_each_file_as_the_office_named_it(cast):
    first = office_file(cast, "SYNTHETIC-βεβαίωση.txt", kind="bank")
    second = office_file(cast, "SYNTHETIC-βεβαίωση.txt", kind="bank", raw=b"SYNTHETIC second")
    folder = post(cast, "owner_a", "documents/bank-pack/", {"ids": [str(first.id), str(second.id)]})
    assert folder.status_code == 200, folder.content
    names = zipfile.ZipFile(io.BytesIO(folder.content)).namelist()
    assert names == ["SYNTHETIC-βεβαίωση.txt", "SYNTHETIC-βεβαίωση (2).txt", "manifest.json"]
    assert saved_as(folder) == "Ο φάκελός σας.zip"
    bank = post(cast, "owner_a", "documents/bank-pack/", {"ids": [str(first.id)], "shelf": "bank"})
    assert saved_as(bank) == "Τραπεζικός φάκελος.zip"


def test_a_file_named_like_the_manifest_does_not_replace_it(cast):
    named = office_file(cast, "manifest.json", raw=b'{"SYNTHETIC": true}')
    pack = post(cast, "owner_a", "documents/bank-pack/", {"ids": [str(named.id)]})
    archive = zipfile.ZipFile(io.BytesIO(pack.content))
    assert archive.namelist() == ["manifest (2).json", "manifest.json"]
    assert json.loads(archive.read("manifest.json"))[0]["file"] == "manifest (2).json"


def test_voice_notes_are_named_by_who_and_when_with_their_text(cast):
    office_voice = stored(
        cast.A,
        "voice-note.wav",
        wav(),
        published=True,
        source="staff",
        right="documents",
        text="SYNTHETIC κείμενο του γραφείου",
    )
    own = stored(
        cast.A, "voice-note.wav", wav(), source="client", uploaded_by=cast.owner_a, right="documents"
    )
    spoken = stored(
        cast.A,
        "voice.wav",
        wav(),
        published=True,
        source="worker",
        right="documents",
        text="SYNTHETIC η απάντηση",
    )
    with tenant_context(cast.A.id):
        AIJob.objects.create(
            kind="voice_reply",
            subject_kind="message",
            subject_id=uuid.uuid4(),
            status="applied",
            output_document=spoken,
        )
    shown = html(cast, "owner_a", "documents/voice/")
    for words in (
        "Από το γραφείο",
        "Η απάντηση του γραφείου, με φωνή AI",
        "Το φωνητικό σας",
        "SYNTHETIC κείμενο του γραφείου",
        "Η φωνή παράγεται από AI",
    ):
        assert words in shown, words
    assert "voice-note.wav" not in shown
    assert f"documents/{office_voice.id}/" not in html(cast, "owner_a", "documents/")
    when = timezone.localtime(office_voice.created_at).strftime("%d-%m-%Y %H.%M")
    saved = cast.client("owner_a").get(cast.page(cast.A, f"documents/{office_voice.id}/download/"))
    assert saved_as(saved) == f"Φωνητικό {when}.wav"
    send(cast, "owner_a", "", document_id=str(own.id))
    conversation = html(cast, "owner_a", "messages/")
    assert f'<audio controls preload="none" src="/b/{cast.A.id}/documents/{own.id}/view/"' in conversation
    assert "Φωνητικό · " + timezone.localtime(own.created_at).strftime("%d/%m/%Y %H:%M") in conversation


def test_today_does_not_repeat_the_folder(cast):
    """The first page repeats nothing the menu already leads to ("why would it be in the starting
    page and also be on the sidebar?"). The office's newest files, shown there as «Από το
    γραφείο», and the bank's are in the folder and the bank folder only."""
    office_file(cast, "SYNTHETIC-a.txt")
    office_file(cast, "SYNTHETIC-bank.txt", kind="bank")
    shown = html(cast, "owner_a", "")
    assert "SYNTHETIC-a.txt" not in shown and "SYNTHETIC-bank.txt" not in shown
    assert 'id="files-title"' not in shown and "Τραπεζικός φάκελος" in shown  # the bank folder: in the menu
    assert "SYNTHETIC-a.txt" in html(cast, "owner_a", "documents/")
    assert "SYNTHETIC-bank.txt" in html(cast, "owner_a", "documents/bank/")
