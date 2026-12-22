"""A refusal a person reads is said in Greek words, never shown as its code.

Found by the feature walk in the Windows app: a client who sent an old .xls read «file_type_or_size», one
whose CSV was saved in the Greek Windows encoding read «utf8_required», and an approval the office had closed
meanwhile answered «approval_conflict». The page prints the answer's `message` as it is; programs read `error`."""

import json

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from core.errors import DomainError
from core.http import NOT_DONE, USER_MESSAGES, failure
from tests.support.acts import post
from tests.support.ceremony import JSON


def in_words(answer):
    return answer["message"] != answer["error"] and any("α" <= letter <= "ω" for letter in answer["message"])


SENT = {
    "an old Excel file": ("βιβλίο εσόδων.xls", b"\xd0\xcf\x11\xe0" + bytes(64), "file_type_or_size", ".xlsx"),
    "a phone's photo": (
        "απόδειξη.heic",
        b"\x00\x00\x00\x18ftypheic" + bytes(64),
        "file_type_or_size",
        ".jpg",
    ),
    "an empty file": ("κενό.pdf", b"", "file_type_or_size", "κενό"),
    "a CSV in the Greek Windows encoding": (
        "ταμείο.csv",
        "ημερομηνία;ποσό\n05/10/2026;12,40\n".encode("cp1253"),
        "utf8_required",
        "UTF-8",
    ),
    "a Word file renamed to pdf": (
        "δήλωση.pdf",
        b"PK\x03\x04" + bytes(64),
        "file_signature_mismatch",
        "κατάληξ",
    ),
    "a damaged Word file": ("σύμβαση.docx", b"PK\x03\x04" + bytes(64), "archive_corrupt", "δεν ανοίγει"),
}


@pytest.mark.parametrize("case", SENT)
def test_a_file_the_app_does_not_take_is_refused_in_words_that_say_what_to_send(cast, case):
    name, raw, code, says = SENT[case]
    response = cast.client("owner_a").post(
        cast.page(cast.A, "documents/upload/"), {"file": SimpleUploadedFile(name, raw)}, headers=JSON
    )
    answer = response.json()
    assert (response.status_code, answer["error"]) == (400, code), answer
    assert in_words(answer) and says in answer["message"], answer["message"]


def test_a_file_over_the_limit_is_refused_in_words(cast, settings):
    settings.MAX_UPLOAD_BYTES = 1024
    response = cast.client("owner_a").post(
        cast.page(cast.A, "documents/upload/"),
        {"file": SimpleUploadedFile("synthetic.pdf", b"%PDF-" + bytes(2048))},
        headers=JSON,
    )
    answer = response.json()
    assert (response.status_code, answer["error"]) == (413, "upload_too_large"), answer
    assert in_words(answer) and "64 MB" in answer["message"]


def test_file_refusals_describe_downloads_outside_the_bank_folder(cast):
    from apps.documents.models import Document
    from core.tenancy import tenant_context
    from tests.support.content import stored

    page = stored(cast.A, "dashboard.html", b"<!doctype html><html>SYNTHETIC</html>", published=True)
    response = cast.client("owner_a").get(cast.page(cast.A, f"documents/{page.id}/download/"), headers=JSON)
    answer = response.json()
    assert (response.status_code, answer["error"]) == (409, "active_html_not_exportable")
    assert "μέσα στην εφαρμογή" in answer["message"] and "τράπεζα" not in answer["message"].lower()

    doc = stored(cast.A, uploaded_by=cast.owner_a)
    with tenant_context(cast.A.id):
        Document.objects.filter(id=doc.id).update(size=256 * 1024 * 1024 + 1)
    response = post(cast, "owner_a", "documents/bank-pack/", {"ids": [str(doc.id)]})
    answer = response.json()
    assert (response.status_code, answer["error"]) == (413, "bank_pack_too_large")
    assert "Επιλέξτε λιγότερα" in answer["message"] and "τράπεζα" not in answer["message"].lower()


def test_office_assignment_refusal_identifies_the_existing_client_membership(cast):
    from tests.support.world import staff

    colleague = staff(cast.firm, cast.owner_a)
    response = cast.client("admin").post(
        "/office/assignments/",
        {"staff_id": str(colleague.id), "business_id": str(cast.A.id), "rights": ["documents"]},
        content_type="application/json",
        headers=JSON,
    )
    answer = response.json()
    assert (response.status_code, answer["error"]) == (409, "person_is_client_member")
    assert "μέλος του συγκεκριμένου πελάτη" in answer["message"] and "email" not in answer["message"].lower()


def test_an_approval_already_decided_says_so_in_words(cast):
    asked = post(
        cast,
        "admin",
        "approvals/create/",
        {"approver": cast.owner_a.pk, "kind": "internal", "title": "SYNTHETIC", "description": "SYNTHETIC"},
    ).json()["id"]
    decide = {"decision": "approved", "version": 1}
    refused = post(cast, "rep", f"approvals/{asked}/decide/", decide)
    answer = refused.json()
    assert (refused.status_code, answer["error"]) == (403, "not_approver")
    assert "Δεν έχετε δικαίωμα" in answer["message"]
    assert "μόνο το πρόσωπο που ορίστηκε" not in answer["message"].lower()
    assert post(cast, "owner_a", f"approvals/{asked}/decide/", decide).status_code == 200
    again = post(cast, "owner_a", f"approvals/{asked}/decide/", decide)
    answer = again.json()
    assert (again.status_code, answer["error"]) == (409, "approval_conflict"), answer
    assert in_words(answer) and "Ανανεώστε τη σελίδα" in answer["message"]


def test_a_refusal_without_words_of_its_own_is_never_shown_as_its_code():
    bare = json.loads(failure(DomainError("some_internal_code", status=409)).content)
    assert bare == {"error": "some_internal_code", "message": NOT_DONE}
    assert in_words(bare)
    worded = json.loads(failure(DomainError("note_required", "Γράψτε γιατί αποσύρεται.")).content)
    assert worded == {"error": "note_required", "message": "Γράψτε γιατί αποσύρεται."}
    for code, expected in USER_MESSAGES.items():
        mapped = json.loads(failure(DomainError(code, status=400)).content)
        assert mapped == {"error": code, "message": expected}
        assert in_words(mapped) and mapped["message"] != NOT_DONE


def test_a_job_the_ai_failed_or_ran_out_of_time_is_said_in_words_and_a_time_without_a_zone_is_shown():
    """Two reasons of a job that was not done showed as their codes on the office's page, and a
    time without a zone would have ended its page in an error (`timezone.utc` left Django in 5.0)."""
    from datetime import datetime
    from core.templatetags.labels import local_time, reasons_label

    said = reasons_label("worker_processing_failed,relay_deadline")
    assert "worker_processing_failed" not in said and "relay_deadline" not in said
    assert "AI" in said and "30 ημέρες" in said
    assert local_time(datetime(2026, 11, 23, 10, 0)) == "23/11/2026 12:00"


def test_ai_exception_reason_codes_have_greek_words_and_probe_pid_guard(tmp_path, monkeypatch):
    """L1 Greek reason labels + X15 probe runner PID creation-time & busy-port guards."""
    import os
    import socket
    from core.templatetags.labels import reasons_label
    from tools.probes import common

    codes = (
        "envelope_changed",
        "ai_conflicts",
        "ai_afm_mismatch",
        "ai_period_mismatch",
        "ai_unconfirmed",
        "ai_words_unconfirmed",
        "file_rejected",
        "stored_file_integrity_failure",
    )
    said = reasons_label(",".join(codes))
    for code in codes:
        assert code not in said
    assert "AI" in said

    pid = os.getpid()
    created = common._process_created(pid)
    assert created is not None
    assert common._alive({"pid": pid, "created": created}) is True
    assert common._alive({"pid": pid, "created": created + 1}) is False

    monkeypatch.setattr(common, "STACK_FILE", tmp_path / "stack.json")
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    try:
        port = sock.getsockname()[1]
        with pytest.raises(RuntimeError, match="already answering"):
            common.start_proc("web", ["python", "-c", "pass"], port=port)
    finally:
        sock.close()


@pytest.mark.parametrize(
    "code, message, expected",
    [
        ("some_bare_batch_code", "", NOT_DONE),
        ("business_identifier_mismatch", "", USER_MESSAGES["business_identifier_mismatch"]),
        ("business_identifier_mismatch", "Ελέγξτε τον ΑΦΜ.", "Ελέγξτε τον ΑΦΜ."),
    ],
)
def test_office_api_each_never_leaks_bare_domain_error_code(cast, code, message, expected):
    """A batch refusal keeps explicit words, otherwise using the same mapping and fallback as failure()."""
    from types import SimpleNamespace
    from core import office_api
    from tests.rules.test_office_api import key
    from tests.support.world import AFM

    item_key, _ = key(cast, scopes=["obligations:write"])
    req = SimpleNamespace(
        key=item_key,
        content_type="application/json",
        body=json.dumps({"items": [{"afm": AFM["A"]}]}).encode("utf-8"),
    )

    def refused(_item, _member):
        raise DomainError(code, message, status=400)

    resp = office_api._each(req, "tasks", refused)
    body = json.loads(resp.content)
    assert resp.status_code == 207
    assert body["results"][0]["error"] == code
    assert body["results"][0]["message"] == expected
    assert in_words(body["results"][0])
