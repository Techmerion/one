"""Readable words elsewhere in a PDF cannot authorize publication of unread pictures."""

import io

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, NumberObject

from tests.support.content import Office, pdf, pictured_pdf
from tests.support.acts import page, post


def mixed_pdf(text, same_page=False, inline=False, nested=False):
    writer = PdfWriter(clone_from=io.BytesIO(pdf((text,))))
    picture = PdfReader(io.BytesIO(pictured_pdf())).pages[0].clone(writer)
    if inline:
        stream = DecodedStreamObject()
        stream.set_data(b"q 500 0 0 700 50 70 cm BI /W 4 /H 4 /CS /G /BPC 8 ID " + b"\x80" * 16 + b"\nEI Q")
        picture[NameObject("/Contents")] = stream
        picture[NameObject("/Resources")] = DictionaryObject()
    if nested:
        for _ in range(5):
            form = DecodedStreamObject()
            form.set_data(picture.get_contents().get_data())
            form.update(
                {
                    NameObject("/Type"): NameObject("/XObject"),
                    NameObject("/Subtype"): NameObject("/Form"),
                    NameObject("/BBox"): ArrayObject([NumberObject(n) for n in (0, 0, 595, 842)]),
                    NameObject("/Resources"): picture["/Resources"],
                }
            )
            stream = DecodedStreamObject()
            stream.set_data(b"/Fm Do")
            picture[NameObject("/Contents")] = stream
            picture[NameObject("/Resources")] = DictionaryObject(
                {NameObject("/XObject"): DictionaryObject({NameObject("/Fm"): writer._add_object(form)})}
            )
    if same_page:
        writer.pages[0].merge_page(picture)
    else:
        writer.add_page(picture)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def matching_text(cast):
    return f"AFM {cast.A.afm} period 2026-09 " + "SYNTHETIC monthly report for this business. " * 8


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"same_page": True},
        {"inline": True},
        {"nested": True},
        {"same_page": True, "inline": True, "nested": True},
    ],
)
def test_unread_pdf_picture_requires_a_person_even_after_a_positive_ai_check(
    cast, jobs, monkeypatch, options
):
    from apps.publishing import extraction

    monkeypatch.setattr(extraction, "ocr_text", lambda raw: "")
    item = Office(cast, jobs, monkeypatch, auto=True).through(
        mixed_pdf(matching_text(cast), **options), name="report.pdf"
    )
    assert (item.status, item.version_id) == ("ready", None), item.script_checks
    assert item.script_checks["review_required"]
    unread = post(cast, "admin", f"office/publish/{item.id}/approve/", {"note": "SYNTHETIC"})
    assert (unread.status_code, unread.json()["error"]) == (409, "rendered_review_required")
    read = post(
        cast,
        "admin",
        f"office/publish/{item.id}/approve/",
        {"note": "SYNTHETIC: all pages reviewed for this business and period.", "rendered_review": "true"},
    )
    assert read.status_code == 200, read.content


def test_mixed_pdf_ocr_assists_both_checks_but_cannot_remove_review(cast, jobs, monkeypatch):
    from apps.publishing import extraction

    words = matching_text(cast) + " SYNTHETIC OCR appendix"
    monkeypatch.setattr(extraction, "ocr_text", lambda raw: words)
    raw = mixed_pdf(matching_text(cast))
    item = Office(cast, jobs, monkeypatch, auto=True).through(raw, name="report.pdf")
    assert (item.status, item.version_id) == ("ready", None), item.script_checks
    assert "ocr_review" in item.script_checks["review_required"]
    assert "SYNTHETIC OCR appendix" in extraction.extract_text(raw, "application/pdf")


def test_text_only_pdf_keeps_automatic_publication(cast, jobs, monkeypatch):
    item = Office(cast, jobs, monkeypatch, auto=True).through(pdf((matching_text(cast),)), name="report.pdf")
    assert item.status == "published", item.script_checks


def test_new_pdf_shows_progress_instead_of_an_old_scan_warning(cast, jobs, monkeypatch):
    office = Office(cast, jobs, monkeypatch, auto=False)
    item_id = office.send(pdf((matching_text(cast),)), name="report.pdf")
    path = f"office/publish/{item_id}/"

    def assert_waiting(expected):
        shown = page(cast, "admin", path)
        assert shown.status_code == 200
        body = shown.content.decode()
        assert expected in body and "Ανανέωση κατάστασης" in body
        assert "παλαιότερο έλεγχο" not in body and 'name="rendered_review"' not in body
        assert f"{path}approve/" not in body

    assert_waiting("Οι αυτόματοι έλεγχοι δεν έχουν ολοκληρωθεί")
    office.scan()
    assert_waiting("Περιμένετε να ολοκληρωθεί ο έλεγχος AI")
    office.check()
    ready = page(cast, "admin", path).content.decode()
    assert f"{path}approve/" in ready and "Ανανέωση κατάστασης" not in ready


@pytest.mark.parametrize("auto", [False, True])
def test_pending_pdf_from_an_older_scan_cannot_skip_review(cast, jobs, monkeypatch, auto):
    from apps.publishing import services

    office = Office(cast, jobs, monkeypatch, auto=auto)
    item_id = office.send(pdf((matching_text(cast),)), name="report.pdf")
    current_prepare = services.prepare_scan

    def older_scan_format(*args):
        prepared = current_prepare(*args)
        for entry in prepared["submissions"].values():
            entry.pop("pdf_review_version", None)  # the actual scan format before R27
        return prepared

    with monkeypatch.context() as before_upgrade:
        before_upgrade.setattr(services, "prepare_scan", older_scan_format)
        office.scan()
    office.check()
    item = office.submission(item_id)
    assert (item.status, item.version_id) == ("ready", None)
    assert "pdf_coverage_unchecked" in item.review_required
    shown = page(cast, "admin", f"office/publish/{item.id}/")
    assert shown.status_code == 200, shown.content
    assert (
        'name="rendered_review"' in shown.content.decode() and "παλαιότερο έλεγχο" in shown.content.decode()
    )
    unread = post(cast, "admin", f"office/publish/{item.id}/approve/", {"note": "SYNTHETIC"})
    assert (unread.status_code, unread.json()["error"]) == (409, "rendered_review_required")
    read = post(
        cast,
        "admin",
        f"office/publish/{item.id}/approve/",
        {"note": "SYNTHETIC: previous pending PDF reviewed.", "rendered_review": "true"},
    )
    assert read.status_code == 200, read.content
