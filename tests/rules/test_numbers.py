"""NUMBERS-01..07: the numbers first and the payment codes. The client's first
page opens with the latest month and the year so far, nothing beside them, provisional until the
office checks them, and the numbers page shows a χρήση month by month. The office enters a month, or its own systems
send it through api/figures/, and nothing sent changes what the office entered. Payments carry an amount and a checked
RF code to copy into e-banking; ΦΜΥ and ΕΦΚΑ payments reach only people with the payroll right."""

from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
import pytest
from django.test import Client
from django.utils import timezone
from apps.audit.models import AuditEvent
from apps.audit.services import lock_audit_chain
from apps.businesses.services import alert_rights, raise_alert
from apps.messaging.models import Message
from apps.notifications.models import Notification
from apps.numbers.kpis import kpis, last_day, picture, year_table
from apps.numbers.models import MonthFigures
from apps.obligations.models import Obligation
from core.errors import DomainError
from core.tenancy import tenant_context
from core.validation import euro_amount, payment_code
from tests.support import world
from tests.support.acts import post

RF = "RF18 5390 0754 7034"  # synthetic, with a valid ISO 11649 check


def row(
    month,
    income,
    expenses,
    final=False,
    as_of=None,
    source="office",
    vat=None,
    income_vat=None,
    expenses_vat=None,
):
    return SimpleNamespace(
        month=month,
        income=None if income is None else Decimal(income),
        expenses=Decimal(expenses),
        final=final,
        as_of=as_of or last_day(month),
        source=source,
        vat=None if vat is None else Decimal(vat),
        income_vat=None if income_vat is None else Decimal(income_vat),
        expenses_vat=None if expenses_vat is None else Decimal(expenses_vat),
    )


def html(cast, who, path):
    response = cast.client(who).get(cast.page(cast.A, path))
    assert response.status_code == 200, response.status_code
    return response.content.decode()


def figures(cast, who="admin", **data):
    return post(cast, who, "office/figures/", data)


def seen(cast, month):
    """The mark the office page carries in a period's «Οριστικοποίηση» form, read from the page itself."""
    import re

    page = html(cast, "admin", "office/numbers/")
    return re.search(
        f'name="month" value="{month}"><input type="hidden" name="seen" value="([0-9a-f]+)"', page
    )[1]


def its_day(days=10):
    """The first page with the calendar open at the day a payment made here is due: an item is in the page only with
    the month it stands in."""
    return f"?day={timezone.localdate() + timedelta(days=days):%Y-%m-%d}"


def payment(cast, who="admin", category="vat", code=RF, amount="1.234,56", **data):
    due = (timezone.localdate() + timedelta(days=10)).isoformat()
    return post(
        cast,
        who,
        "office/obligations/create/",
        {"category": category, "amount": amount, "code": code, "due_date": due, **data},
    )


def api(cast, months, token=None):
    return Client(REMOTE_ADDR="127.0.0.1").post(
        cast.page(cast.A, "api/figures/"),
        {"months": months},
        content_type="application/json",
        headers=world.worker_headers(token or cast.mydata_token),
    )


# NUMBERS-01: the two spans the first page shows, and a χρήση month by month ------------------------------------------


def test_no_months_no_numbers():
    assert kpis([]) is None


def test_the_latest_month_and_the_year_so_far_and_nothing_beside_them():
    rows = (
        [row(f"2025-{m:02d}", "100", "60") for m in range(1, 13)]
        + [row(f"2026-{m:02d}", "200", "50", final=True) for m in range(1, 9)]
        + [row("2026-09", "300", "400", as_of=date(2026, 9, 15))]
    )
    shown = kpis(rows)
    assert shown["current"]["title"] == "Σεπτέμβριος 2026" and shown["current"]["period"] == "1 – 15/09/2026"
    assert shown["current"]["result"] == Decimal("-100") and not shown["current"]["final"]
    so_far = shown["so_far"]
    assert so_far["title"] == "Από την αρχή του 2026" and not so_far["final"] and so_far["missing"] == []
    assert (so_far["income"], so_far["expenses"]) == (Decimal("1900"), Decimal("800"))
    assert so_far["period"] == "1/1 – 15/09/2026" and shown["years"] == [2026, 2025] and not shown["mydata"]
    # No last quarter, no last year and no comparison with a year earlier: "just the two numbers".
    assert (
        set(shown) == {"current", "so_far", "as_of", "mydata", "years", "quarterly"}
        and "compare" not in so_far
    )


def test_a_missing_month_is_named_never_hidden_in_a_smaller_total():
    rows = [row("2026-01", "100", "10"), row("2026-03", "100", "10", source="mydata")] + [
        row(f"2025-{m:02d}", "50", "5") for m in (1, 2, 3)
    ]
    shown = kpis(rows)
    so_far = shown["so_far"]
    assert (
        so_far["missing"] == ["Φεβρουάριος 2026"] and so_far["income"] == Decimal("200") and shown["mydata"]
    )


def test_an_earlier_month_covered_only_in_part_is_named():
    """A month the office entered only up to a day counted in the year so far as if it were whole. It is
    named with the day its figures reach; the latest month's cover is the period itself, said beside the title."""
    rows = [
        row("2026-01", "100", "10"),
        row("2026-02", "100", "10", as_of=date(2026, 2, 20)),
        row("2026-03", "100", "10", as_of=date(2026, 3, 10)),
    ]
    so_far = kpis(rows)["so_far"]
    assert so_far["partial"] == ["Φεβρουάριος 2026 (έως 20/02)"] and so_far["period"] == "1/1 – 10/03/2026"
    assert kpis([rows[0], row("2026-02", "1", "1")])["so_far"]["partial"] == []


def test_the_first_page_draws_the_latest_quarter_as_the_offices_report_does():
    """What the office's quarterly report shows is the first page's main picture: income and its
    VAT, expenses and their VAT, the estimated VAT, and the same amounts beside the quarter before and the same
    quarter a year earlier."""
    rows = [
        row("2025-Q4", "1000", "400", final=True, income_vat="240", expenses_vat="96", vat="144"),
        row("2026-Q3", "2000", "500", final=True, income_vat="480", expenses_vat="120", vat="360"),
        row("2026-Q4", "1500", "600", final=True, income_vat="360", expenses_vat="144", vat="216"),
        row("2026-10", "9", "9"),  # a month left from before: not shown
    ]
    shown = picture(rows, quarterly=True)
    assert shown["title"] == "Δ΄ τρίμηνο 2026" and shown["covers"] == "01/10/2026 έως 31/12/2026"
    assert shown["whole"] and shown["final"] and shown["quarterly"]
    assert [(line["label"], line["amount"]) for line in shown["lines"]] == [
        ("Σύνολο εσόδων", Decimal("1500")),
        ("ΦΠΑ εσόδων", Decimal("360")),
        ("Σύνολο εξόδων", Decimal("600")),
        ("ΦΠΑ εξόδων", Decimal("144")),
    ]
    assert shown["vat"] == {"amount": Decimal("216"), "status": "Χρεωστικό"}
    assert [column["title"] for column in shown["compare"]["columns"]] == [
        "Δ΄ τρίμηνο 2026",
        "Γ΄ τρίμηνο 2026",
        "Δ΄ τρίμηνο 2025",
    ]
    income = shown["compare"]["lines"][0]
    assert income["before"]["amount"] == Decimal("2000") and income["year_ago"]["amount"] == Decimal("1000")
    assert income["before_change"] == {"percent": "−25,0%", "note": ""}
    assert income["year_ago_change"] == {"percent": "+50,0%", "note": ""}


def test_the_first_page_compares_whole_periods_only_and_shows_nothing_missing_as_zero():
    rows = [
        row("2026-Q3", "2000", "500", final=True),
        row("2026-Q4", None, "600", as_of=date(2026, 11, 22), income_vat="360"),
    ]
    shown = picture(rows, quarterly=True)
    assert not shown["whole"] and shown["covers"] == "01/10/2026 έως 22/11/2026" and shown["vat"] is None
    lines = {line["label"]: line for line in shown["lines"]}
    # Income not confirmed yet hides its VAT with it; a period without its expenses' VAT has no line for it.
    assert lines["Σύνολο εσόδων"]["note"] == lines["ΦΠΑ εσόδων"]["note"] == "Σε έλεγχο"
    assert lines["ΦΠΑ εσόδων"]["amount"] is None and "ΦΠΑ εξόδων" not in lines
    expenses = next(line for line in shown["compare"]["lines"] if line["label"] == "Σύνολο εξόδων")
    assert expenses["before_change"] == {"percent": "", "note": "Μη συγκρίσιμο"}  # the quarter has not closed
    assert expenses["year_ago"] == {"amount": None, "note": "Δεν υπάρχουν στοιχεία"}
    assert expenses["year_ago_change"] == {"percent": "", "note": ""}
    assert (
        picture([], quarterly=True) is None and picture(rows) is None
    )  # by month: no quarter is its picture
    assert picture([row("2026-09", "1", "1")])["compare"] is None  # nothing to stand beside it


def test_a_month_the_office_entered_only_in_part_is_named_and_never_compared(cast):
    """The first page shows the latest period beside the one before it and the same one a year
    earlier, and the year, month by month, is on «Οι αριθμοί σας»: a month entered up to a day is named there with
    that day, a month without figures says so, and the first page works out no change against a month without them."""
    year = timezone.localdate().year - 1  # a past year: its months are all in the past, whatever today is
    assert (
        figures(cast, month=f"{year}-03", income="100", expenses="10", as_of=f"{year}-03-20").status_code
        == 201
    )
    assert figures(cast, month=f"{year}-05", income="100", expenses="10").status_code == 201
    numbers = html(cast, "owner_a", f"numbers/?year={year}")
    assert "έως 20/03" in numbers and "<small>Χωρίς στοιχεία</small>" in numbers
    assert figures(cast, month=f"{year - 1}-05", income="50", expenses="10").status_code == 201
    shown = html(cast, "owner_a", "")
    assert f"Μάιος {year}" in shown and f"01/05/{year} έως 31/05/{year}" in shown
    assert "Δεν υπάρχουν στοιχεία" in shown and "+100,0%" in shown  # April: none; a year earlier: 50


def test_a_past_year_month_by_month_and_this_year_up_to_now():
    rows = [
        row("2025-01", "100", "60"),
        row("2025-12", "100", "160"),
        row("2026-01", "10", "1"),
        row("2026-03", "10", "1", as_of=date(2026, 3, 10)),
    ]
    past = year_table(rows, 2025, date(2026, 3, 20))
    assert len(past["months"]) == 12 and past["missing"] == 10 and past["total"]["result"] == Decimal("-20")
    assert past["months"][11]["result"] == Decimal("-60")
    now = year_table(rows, 2026, date(2026, 3, 20))
    assert [m["name"] for m in now["months"]] == ["Ιανουάριος", "Φεβρουάριος", "Μάρτιος"]
    assert now["missing"] == 1 and now["months"][1]["row"] is None and now["months"][2]["partial"]
    later = year_table(rows, 2026, date(2026, 4, 2))  # April shows once it has figures
    assert [m["name"] for m in later["months"]] == ["Ιανουάριος", "Φεβρουάριος", "Μάρτιος"] and later[
        "missing"
    ] == 1


def test_a_years_table_says_when_and_from_where_its_own_months_came():
    """The line under an earlier year's table gave the latest month's date, and myDATA from any year."""
    rows = [row("2025-12", "100", "60"), row("2026-03", "10", "1", as_of=date(2026, 3, 10), source="mydata")]
    assert (
        year_table(rows, 2025, date(2026, 3, 20))["as_of"],
        year_table(rows, 2025, date(2026, 3, 20))["mydata"],
    ) == (date(2025, 12, 31), False)
    assert (
        year_table(rows, 2026, date(2026, 3, 20))["as_of"],
        year_table(rows, 2026, date(2026, 3, 20))["mydata"],
    ) == (date(2026, 3, 10), True)


# NUMBERS-02: amounts as people type them, payment codes checked before they reach anyone -----------------------------


@pytest.mark.parametrize(
    "typed,amount",
    [
        ("1.234,56", "1234.56"),
        ("1234,5", "1234.50"),
        ("1234.56", "1234.56"),
        ("1.234", "1234.00"),
        ("1.234.567", "1234567.00"),
        (" 99 € ", "99.00"),
        (12, "12.00"),
        (412.3, "412.30"),
    ],
)
def test_amounts_as_people_type_them(typed, amount):
    assert euro_amount(typed) == Decimal(amount)


@pytest.mark.parametrize(
    "typed", ["", "abc", "-5", "1,2,3", "12.345,678", True, "1" * 13, 412.305]
)  # a JSON number's point is decimal: never read as 412.305,00 €
def test_amounts_that_are_refused(typed):
    with pytest.raises(DomainError):
        euro_amount(typed)


def test_payment_codes_are_checked():
    assert payment_code("rf18 5390 0754 7034") == "RF18539007547034"
    assert payment_code("1234-5678-9012") == "123456789012"
    for wrong in ["RF19 5390 0754 7034", "RF18 5390 0754 7035", "12345", "XX18 5390 0754", ""]:
        with pytest.raises(DomainError):
            payment_code(wrong)


def test_an_export_with_a_mapped_heading_twice_is_refused_never_read_from_the_last(cast):
    """Of two `amount` columns (120 and 780) the last one was read, in CSV and XLSX
    alike. A heading the mapping reads occurs once; one it does not read may repeat."""
    import io
    import json
    from openpyxl import Workbook
    from apps.numbers.importers import parse_export

    afm, when = cast.A.afm, "2026-09"
    mapping = {
        "afm": "afm",
        "period": "period",
        "figures": {"turnover": {"column": "amount", "explanation": "SYNTHETIC"}},
    }

    def workbook(headings, values):
        book, out = Workbook(), io.BytesIO()
        book.active.append(headings)
        book.active.append(values)
        book.save(out)
        return out.getvalue()

    def exports(headings, values):
        line = ",".join(str(value) for value in values)
        pairs = ", ".join(f"{json.dumps(h)}: {json.dumps(str(v))}" for h, v in zip(headings, values))
        tags = "".join(f"<{h}>{v}</{h}>" for h, v in zip(headings, values))
        return {
            "csv": f"{','.join(headings)}\n{line}\n".encode(),
            "xlsx": workbook(headings, values),
            "json": f"{{{pairs}}}".encode(),
            "xml": f"<rows><row>{tags}</row></rows>".encode(),
        }

    for headings, values in (
        (["afm", "period", "amount", "amount"], [afm, when, 120, 780]),
        (["afm", "period", "amount", "note", "amount"], [afm, when, 780, "x", 120]),
        (["afm", "afm", "period", "amount"], [afm, afm, when, 120]),
    ):
        for extension, raw in exports(headings, values).items():
            with pytest.raises(DomainError) as refused:
                parse_export(raw, extension, mapping, afm, when)
            assert refused.value.code == "ambiguous_export_column", (extension, headings)
            assert "φορές" in refused.value.message
    for extension, raw in exports(
        ["afm", "period", "amount", "note", "note"], [afm, when, 120, "x", "y"]
    ).items():
        assert parse_export(raw, extension, mapping, afm, when)["turnover"]["value"] == "120", extension


SHIFT_MAPPING = {
    "afm": "afm",
    "period": "period",
    "figures": {
        "Έσοδα": {"column": "revenue", "explanation": "SYNTHETIC έσοδα", "kind": "headline"},
        "Έξοδα": {"column": "cost", "explanation": "SYNTHETIC έξοδα"},
        "ΦΠΑ": {"column": "vat", "explanation": "SYNTHETIC ΦΠΑ", "kind": "vat"},
    },
}
SHIFT_HEADINGS = ["afm", "period", "revenue", "cost", "vat"]


def shift_workbook(*rows):
    import io
    from openpyxl import Workbook

    book, out = Workbook(), io.BytesIO()
    for cells in rows:
        book.active.append(cells)
    book.save(out)
    return out.getvalue()


def test_a_value_too_many_refuses_the_export_and_never_moves_the_numbers_a_column(cast):
    """In a comma-separated export 12345,67 was read as income 12345 and expenses 67, the
    expenses stood as the VAT and the VAT was dropped; a workbook row with one cell more than its headings lost that
    cell. Both were read without a word. A value stands under the heading it belongs to, or nothing is read."""
    from apps.numbers.importers import parse_export

    afm, when = cast.A.afm, "2026-09"

    def read(raw, extension="csv", mapping=SHIFT_MAPPING):
        return {
            name: figure["value"] for name, figure in parse_export(raw, extension, mapping, afm, when).items()
        }

    def refused(raw, extension="csv", mapping=SHIFT_MAPPING):
        with pytest.raises(DomainError) as stopped:
            parse_export(raw, extension, mapping, afm, when)
        return stopped.value

    head = ",".join(SHIFT_HEADINGS)
    right = {"Έσοδα": "12345.67", "Έξοδα": "8000", "ΦΠΑ": "-1200"}
    assert read(f"{head}\n{afm},{when},12345.67,8000,-1200\n".encode()) == right
    # The decimals written with the mark that separates the columns: one value too many.
    shifted = refused(f"{head}\n{afm},{when},12345,67,8000,-1200\n".encode())
    assert shifted.code == "export_row_shape" and "6 τιμές κάτω από 5 επικεφαλίδες" in shifted.message
    # An empty field at the end does not make the line right: the VAT would have been read from the expenses.
    assert refused(f"{head}\n{afm},{when},12345,67,8000,\n".encode()).code == "export_row_shape"
    # A field too few moves the values to the left: with a column after the ones read, nothing else would say so.
    short = refused(f"{head},count\n{afm},{when},8000,-1200,3\n".encode())
    assert short.code == "export_row_shape" and "5 τιμές κάτω από 6 επικεφαλίδες" in short.message
    # The same line shape throughout, as a spreadsheet saves it (a mark after the last column): read as it is,
    # and refused once a value stands under the heading that has no name.
    assert read(f"{head},\n{afm},{when},12345.67,8000,-1200,\n".encode()) == right
    assert refused(f"{head},\n{afm},{when},12345,67,8000,-1200\n".encode()).code == "export_row_shape"
    # Another mark for the columns, named in the mapping, leaves the comma to the amounts: never read as a number
    # with other digits (the amount check refuses it, as before).
    semicolons = f"{head}\n{afm},{when},12345,67,8000,-1200\n".replace(",", ";").replace(
        "12345;67", "12345,67"
    )
    assert refused(semicolons.encode(), mapping={**SHIFT_MAPPING, "delimiter": ";"}).code == "invalid_decimal"

    sheet = {"Έσοδα": "12000", "Έξοδα": "8000", "ΦΠΑ": "-1200"}
    assert read(shift_workbook(SHIFT_HEADINGS, [afm, when, 12000, 8000, -1200]), "xlsx") == sheet
    extra = refused(shift_workbook(SHIFT_HEADINGS, [afm, when, 12000, 67, 8000, -1200]), "xlsx")
    assert extra.code == "export_row_shape" and "6 τιμές κάτω από 5 επικεφαλίδες" in extra.message
    # Empty cells after the last heading are how a sheet is saved: they change nothing.
    for tail in ([None], [""], ["  ", None]):
        assert read(shift_workbook(SHIFT_HEADINGS, [afm, when, 12000, 8000, -1200, *tail]), "xlsx") == sheet
    assert read(shift_workbook([*SHIFT_HEADINGS, None, ""], [afm, when, 12000, 8000, -1200]), "xlsx") == sheet
    # A value under a heading with no name, after the last named one, is the same fault.
    unnamed = refused(shift_workbook([*SHIFT_HEADINGS, ""], [afm, when, 12000, 67, 8000, -1200]), "xlsx")
    assert unnamed.code == "export_row_shape"
    # A cell left out is still the missing value it was.
    assert refused(shift_workbook(SHIFT_HEADINGS, [afm, when, 12000, 8000]), "xlsx").code == (
        "missing_or_formula_value"
    )


@pytest.mark.parametrize("extension", ["csv", "xlsx"])
def test_a_shifted_export_stops_before_publication_whatever_the_model_says(
    cast, jobs, monkeypatch, extension
):
    """F1 as the client met it: with the office's key publishing on its own and the model agreeing, the shifted file
    was published with 67 € of expenses and 8.000 € of VAT to pay instead of a credit of 1.200 €. It stops in the
    checks, the office is told why, and the client's page keeps the numbers of the file that was right."""
    from tests.support.acts import page
    from tests.support.content import Model, Office
    from apps.businesses.models import OfficeAlert

    office, afm, when = Office(cast, jobs, monkeypatch, auto=True), cast.A.afm, "2026-09"
    agrees = {"afm": afm, "period": when, "evidence": f"{afm} {when}", "conflicts": []}

    def export(*amounts):
        if extension == "xlsx":
            return shift_workbook(SHIFT_HEADINGS, [afm, when, *amounts])
        return (
            ",".join(SHIFT_HEADINGS) + f"\n{afm},{when}," + ",".join(str(a) for a in amounts) + "\n"
        ).encode()

    def sent(raw):
        return office.through(
            raw,
            name=f"numbers-{afm}-{when}.{extension}",
            model=Model(afm=agrees),
            source_ref="synthetic-numbers",
            mapping=SHIFT_MAPPING,
            numbers_source="epsilon",
        )

    def client_reads():
        datasets = page(cast, "owner_a", "numbers/").context["datasets"]
        return [
            (figure["label"], figure["shown"], figure["status"])
            for dataset in datasets
            for figure in dataset["headline"] + dataset["figures"]
        ]

    first = sent(export(12000, 8000, -1200))
    assert first.status == "published"
    right = client_reads()
    assert [(label, status) for label, _shown, status in right] == [
        ("Έσοδα", None),
        ("Έξοδα", None),
        ("ΦΠΑ", "Πιστωτικό"),
    ]
    assert "8.000" in right[1][1] and "1.200" in right[2][1]
    shifted = sent(export(12000, 67, 8000, -1200))
    assert shifted.status == "exception" and shifted.version_id is None
    assert shifted.script_checks == {"ok": False, "errors": ["export_row_shape"]}
    with tenant_context(cast.A.id):
        alert = OfficeAlert.objects.get(subject_id=shifted.id, kind="publication_exception")
        assert alert.detail == "export_row_shape" and alert.resolved_at is None
    assert client_reads() == right


def test_an_export_read_before_the_upgrade_is_read_again_before_it_can_be_published(cast, jobs, monkeypatch):
    """An export waiting for a person's yes at the upgrade kept the figures the
    earlier parser had read from it, a column on, and «Έγκριση» published them. The upgrade empties what was read
    (publishing 0007) and the first sweep reads each file again: an export that is right is ready as before, and a
    shifted one stops with its reason, as one sent today."""
    from importlib import import_module
    from django.db import connection
    from apps.businesses.models import OfficeAlert
    from apps.notifications.models import Notification
    from apps.numbers import importers
    from apps.publishing.services import backfill_figures
    from tests.support.acts import page, post
    from tests.support.content import Model, Office

    office, afm = Office(cast, jobs, monkeypatch), cast.A.afm  # no publishing on its own: a person's yes
    real = importers.parse_export

    def earlier(raw, extension, mapping, expected_afm, expected_period):
        """The parser as it was: of 12000,67,8000,-1200 under three headings it kept the first three amounts."""
        head, row = raw.decode().splitlines()
        return real(
            (head + "\n" + ",".join(row.split(",")[:5]) + "\n").encode(),
            extension,
            mapping,
            expected_afm,
            expected_period,
        )

    def waiting(when, *amounts):
        raw = (
            ",".join(SHIFT_HEADINGS) + f"\n{afm},{when}," + ",".join(str(a) for a in amounts) + "\n"
        ).encode()
        item = office.through(
            raw,
            name=f"numbers-{afm}-{when}.csv",
            model=Model(afm={"afm": afm, "period": when, "evidence": f"{afm} {when}", "conflicts": []}),
            source_ref=f"synthetic-numbers-{when}",
            period=when,
            mapping=SHIFT_MAPPING,
            numbers_source="epsilon",
        )
        assert item.status == "ready" and item.figures_enc, item.script_checks
        return item

    def client_reads():
        return [
            (dataset["period"], figure["label"], figure["shown"], figure["status"])
            for dataset in page(cast, "owner_a", "numbers/").context["datasets"]
            for figure in dataset["headline"] + dataset["figures"]
        ]

    def approve(item):
        return post(cast, "admin", f"office/publish/{item.id}/approve/", {})

    monkeypatch.setattr(importers, "parse_export", earlier)
    right, shifted = waiting("2026-08", 12000, 8000, -1200), waiting("2026-09", 12000, 67, 8000, -1200)
    monkeypatch.setattr(importers, "parse_export", real)
    migration = import_module("apps.publishing.migrations.0007_delivery_order_and_report_figures")
    with tenant_context(cast.A.id), connection.cursor() as cursor:
        migration.empty_waiting_exports(cursor, cast.A.id)  # one client's pass of the upgrade
    # Until the first sweep neither can be published: nothing read stands for them.
    for item in (right, shifted):
        refused = approve(item)
        assert (refused.status_code, refused.json()["error"]) == (409, "numbers_not_prepared")
    assert client_reads() == []
    assert backfill_figures(cast.A.id) == 1
    stopped = office.submission(shifted.id)
    assert (stopped.status, stopped.script_checks["ok"], stopped.script_checks["errors"]) == (
        "exception",
        False,
        ["export_row_shape"],
    )
    with tenant_context(cast.A.id):
        alert = OfficeAlert.objects.get(subject_id=shifted.id, kind="publication_exception")
        assert alert.detail == "export_row_shape" and alert.resolved_at is None
        assert Notification.objects.filter(event_key=f"publication-exception:{shifted.id}").exists()
    assert approve(shifted).status_code == 409
    assert backfill_figures(cast.A.id) == 0  # nothing left to read: the sweep's next start changes nothing
    assert approve(right).status_code == 200 and office.submission(right.id).status == "published"
    reads = client_reads()
    assert [(period, label) for period, label, _shown, _status in reads] == [
        ("2026-08", "Έσοδα"),
        ("2026-08", "Έξοδα"),
        ("2026-08", "ΦΠΑ"),
    ]
    assert "8.000" in reads[1][2] and ("1.200" in reads[2][2], reads[2][3]) == (True, "Πιστωτικό")
    with tenant_context(cast.A.id):
        assert OfficeAlert.objects.filter(kind="publication_exception", detail="export_row_shape").exists()


def test_backfill_figures_skips_transient_storage_errors_without_starving_later_exports(
    cast, jobs, monkeypatch
):
    """A transiently unreadable export at the front of the queue must not starve a
    later waiting export from being prepared in the same backfill pass."""
    from apps.publishing import services as publishing_services
    from apps.publishing.models import Submission
    from apps.publishing.services import backfill_figures
    from tests.support.content import Model, Office

    office = Office(cast, jobs, monkeypatch)
    afm = cast.A.afm

    def waiting(when):
        raw = (",".join(SHIFT_HEADINGS) + f"\n{afm},{when},12000,8000,-1200\n").encode()
        item = office.through(
            raw,
            name=f"numbers-{afm}-{when}.csv",
            model=Model(afm={"afm": afm, "period": when, "evidence": f"{afm} {when}", "conflicts": []}),
            source_ref=f"synthetic-backfill-{when}",
            period=when,
            mapping=SHIFT_MAPPING,
            numbers_source="epsilon",
        )
        assert item.status == "ready"
        with tenant_context(cast.A.id):
            Submission.objects.filter(id=item.id).update(figures_enc=b"")
        return item

    broken, healthy = waiting("2026-06"), waiting("2026-07")
    real_read = publishing_services.read_object

    def flaky_read(doc):
        if doc.id == broken.document_id:
            raise OSError("temporary storage hiccup")
        return real_read(doc)

    monkeypatch.setattr(publishing_services, "read_object", flaky_read)
    assert backfill_figures(cast.A.id, limit=1) == 1
    assert office.submission(healthy.id).figures_enc != b""
    assert office.submission(broken.id).figures_enc == b""
    monkeypatch.setattr(publishing_services, "read_object", real_read)
    assert backfill_figures(cast.A.id, limit=1) == 1
    assert office.submission(broken.id).figures_enc != b""


# NUMBERS-03: the office enters a month; the client sees it first, provisional until the office checks it ------------


def test_the_office_enters_a_month_and_the_client_sees_it_first(cast):
    month = f"{timezone.localdate():%Y-%m}"
    response = figures(cast, month=month, income="12.450,00", expenses="8.300")
    assert response.status_code == 201, response.content
    assert response.json()["message"].endswith("ως προσωρινά.")
    page = html(cast, "owner_a", "")
    # The numbers and the calendar side by side, then what is needed from the client.
    assert page.index('id="picture-title"') < page.index('id="calendar"') < page.index('id="pending"')
    assert "12.450,00 €" in page and "8.300,00 €" in page and "Προσωρινά" in page
    assert 'id="picture-title"' not in html(cast, "helper", "")  # no reports right, no numbers
    assert (
        figures(cast, month=month, action="finalize").json()["error"] == "figures_changed"
    )  # no page's mark
    mark = seen(cast, month)
    assert figures(cast, month=month, action="finalize", seen=mark).status_code == 201
    # Repeating the exact same valid finalization keeps the month final without writing a second audit event.
    assert figures(cast, month=month, action="finalize", seen=mark).status_code == 201
    assert "Οριστικά" in html(cast, "owner_a", "")
    with tenant_context(cast.A.id):
        item = MonthFigures.objects.get(month=month)
        assert (
            item.final
            and item.source == "office"
            and item.as_of == min(last_day(month), timezone.localdate())
        )
        assert list(
            AuditEvent.objects.filter(object_id=str(item.id))
            .order_by("sequence")
            .values_list("event", flat=True)
        ) == ["figures.saved", "figures.finalized"]


def test_figures_a_sync_changed_after_the_page_opened_are_not_marked_final(cast):
    """The page showed 120, a sync made it 780, «Οριστικοποίηση» from that page
    marked 780 final and the next sync's 800 was kept out. The newer figures stay provisional until a fresh page."""
    year = timezone.localdate().year - 1

    def synced(name, month, income):
        return api(cast, [{name: month, "income": income, "expenses": "1"}]).json()["months"][0]["status"]

    for month, name in ((f"{year}-03", "month"), (f"{year}-Q1", "quarter")):
        if name == "quarter":
            assert figures(cast, action="period", figures_period="quarter").status_code == 200
        assert synced(name, month, "120") == "saved"
        old_page = seen(cast, month)  # the office opens the client's page: 120
        assert synced(name, month, "780") == "saved"
        stale = figures(cast, month=month, action="finalize", seen=old_page)
        assert stale.status_code == 409 and stale.json()["error"] == "figures_changed"
        assert "Ανανεώστε τη σελίδα" in stale.json()["message"]
        with tenant_context(cast.A.id):
            assert not MonthFigures.objects.get(month=month).final
        assert synced(name, month, "800") == "saved"  # still provisional: the next sync is taken
        fresh = seen(cast, month)
        assert fresh != old_page
        assert figures(cast, month=month, action="finalize", seen=fresh).status_code == 201
        assert figures(cast, month=month, action="finalize", seen=fresh).status_code == 201  # pressed again
        with tenant_context(cast.A.id):
            item = MonthFigures.objects.get(month=month)
            assert item.final and item.income == Decimal("800")
        assert synced(name, month, "900") == "kept"


def test_a_month_is_refused_in_the_future_or_with_a_date_outside_it(cast):
    today = timezone.localdate()
    assert (
        figures(cast, month=f"{today.year + 1}-01", income="1", expenses="1").json()["error"]
        == "future_month"
    )
    assert figures(cast, month="2026-13", income="1", expenses="1").json()["error"] == "invalid_month"
    assert (
        figures(cast, month="2025-02", income="1", expenses="1", as_of="2025-03-01").json()["error"]
        == "invalid_as_of"
    )
    assert (  # well formed and no day of the calendar: said in words, like any date outside the month
        figures(cast, month="2025-02", income="1", expenses="1", as_of="2025-02-30").json()["error"]
        == "invalid_as_of"
    )
    assert figures(cast, month="2025-02", income="-1", expenses="1").json()["error"] == "invalid_amount"
    assert figures(cast, month="2025-02", action="finalize", seen="0").json()["error"] == "month_not_found"


def test_only_the_office_enters_figures(cast):
    assert figures(cast, "owner_a", month="2025-05", income="1", expenses="1").status_code == 403
    assert figures(cast, "clerk", month="2025-05", income="1", expenses="1").status_code == 201
    page = html(cast, "admin", "office/numbers/")
    assert 'id="new-figures"' in page and "Μάιος 2025" in page


def test_the_numbers_page_shows_a_chosen_year_month_by_month(cast):
    for month, income in (("2025-01", "100"), ("2025-02", "300"), (f"{timezone.localdate():%Y-%m}", "7")):
        assert figures(cast, month=month, income=income, expenses="50", final="on").status_code == 201
    latest = html(cast, "owner_a", "numbers/")
    assert f"Χρήση {timezone.localdate().year}, μήνα με μήνα" in latest and "?year=2025" in latest
    past = html(cast, "owner_a", "numbers/?year=2025")
    assert "Χρήση 2025, μήνα με μήνα" in past and "10 μήνες χωρίς στοιχεία" in past and "250,00 €" in past
    assert "Χρήση 2025, μήνα με μήνα" not in html(cast, "owner_a", "numbers/?year=1999")


# NUMBERS-04: the office's systems send months and never change what the office entered -----------------------------


def test_the_offices_systems_never_change_what_the_office_entered(cast):
    assert figures(cast, month="2025-03", income="500", expenses="100").status_code == 201
    response = api(
        cast,
        [
            {"month": "2025-03", "income": "999.99", "expenses": "1"},
            {"month": "2025-04", "income": "200", "expenses": "50.5", "final": True},
        ],
    )
    assert response.status_code == 200, response.content
    assert response.json()["months"] == [
        {"month": "2025-03", "status": "kept", "final": False},
        {"month": "2025-04", "status": "saved", "final": False},
    ]
    assert (
        api(cast, [{"month": "2025-04", "income": "210", "expenses": "50.5"}]).json()["months"][0]["status"]
        == "saved"
    )
    with tenant_context(cast.A.id):
        march, april = MonthFigures.objects.get(month="2025-03"), MonthFigures.objects.get(month="2025-04")
        assert march.income == Decimal("500") and march.source == "office"
        assert april.income == Decimal("210") and april.source == "mydata" and not april.final
        assert AuditEvent.objects.filter(event="figures.saved", metadata__source="mydata").count() == 2
    assert "με στοιχεία από τα συστήματα του γραφείου" in html(cast, "owner_a", "numbers/")


def test_the_figures_api_needs_its_own_scope_and_takes_all_or_nothing(cast):
    one = [{"month": "2025-04", "income": "1", "expenses": "1"}]
    assert api(cast, one, cast.publisher_token).status_code == 401
    assert api(cast, []).json()["error"] == "invalid_months"
    assert api(cast, one * 37).json()["error"] == "invalid_months"
    future = {"month": f"{timezone.localdate().year + 1}-01", "income": "1", "expenses": "1"}
    assert api(cast, one + [future]).json()["error"] == "future_month"
    with tenant_context(cast.A.id):
        assert not MonthFigures.objects.exists()


# NUMBERS-05: a payment with its amount and code to copy into e-banking ---------------------------------------------


def test_a_payment_with_its_code_to_copy(cast):
    response = payment(cast, title="ΦΠΑ Σεπτεμβρίου 2026")
    assert response.status_code == 201, response.content
    assert response.json()["message"] == "Η πληρωμή προστέθηκε και ο πελάτης ειδοποιήθηκε."
    # Only with its month open. The page is asked for an earlier month, never the payment's: the bare first page
    # holds the code whenever today and today + 10 days share a month.
    earlier = f"?month={timezone.localdate() - timedelta(days=40):%Y-%m}"
    assert 'data-copy-value="RF18539007547034"' not in html(cast, "owner_a", earlier)
    page = html(cast, "owner_a", its_day())
    # On its day in the calendar, which opens with it.
    assert f'data-day-panel="{its_day()[5:]}">' in page and 'aria-current="date"' in page
    assert "1.234,56 €" in page and "RF18 5390 0754 7034" in page
    assert 'data-copy-value="RF18539007547034"' in page and 'data-copy-value="1234,56"' in page
    with tenant_context(cast.A.id):
        item = Obligation.objects.get(id=response.json()["id"])
        assert item.category == "vat" and item.right == "tasks" and b"RF18" not in bytes(item.payment_enc)
        told = set(Notification.objects.filter(obligation=item).values_list("recipient_id", flat=True))
    assert {cast.owner_a.id, cast.rep.id} <= told
    detail = html(cast, "owner_a", f"obligations/{item.id}/")
    assert ">Πλήρωσα<" in detail and "Δικαιούχος: ΑΑΔΕ" in detail
    paid = post(
        cast, "owner_a", f"obligations/{item.id}/action/", {"action": "submit", "revision": item.revision}
    )
    assert paid.status_code == 200, paid.content
    waiting = html(cast, "owner_a", its_day())  # it waits for the office now, still on its day
    assert 'data-copy-value="RF18539007547034"' not in waiting and "ΦΠΑ Σεπτεμβρίου 2026" in waiting
    assert "Δηλώθηκε η πληρωμή" in html(cast, "owner_a", f"obligations/{item.id}/")


def paid_payment(cast, **data):
    """A payment the client said was made: its id, and when «Πλήρωσα» was pressed."""
    item = payment(cast, title="SYNTHETIC ΦΠΑ", **data).json()["id"]
    assert (
        post(cast, "owner_a", f"obligations/{item}/action/", {"action": "submit", "revision": 1}).status_code
        == 200
    )
    with tenant_context(cast.A.id):
        return item, Obligation.objects.get(id=item).submitted_at


def office_act(cast, item, action, revision, note="SYNTHETIC note"):
    return post(
        cast, "admin", f"obligations/{item}/action/", {"action": action, "revision": revision, "note": note}
    )


def reminded(cast, item, monkeypatch):
    """The reminders the next cycle makes for `item`, run one minute after its next reminder falls due."""
    from apps.obligations.services import reminders

    with tenant_context(cast.A.id):
        due = Obligation.objects.get(id=item).next_reminder_at
        before = set(Notification.objects.filter(obligation_id=item).values_list("event_key", flat=True))
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: due + timedelta(minutes=1))
        with tenant_context(cast.A.id):
            lock_audit_chain()
            reminders()
    with tenant_context(cast.A.id):
        return (
            set(Notification.objects.filter(obligation_id=item).values_list("event_key", flat=True)) - before
        )


def test_asking_for_the_evidence_of_a_payment_keeps_it_paid_and_asks_for_no_money(cast, monkeypatch):
    """After «Πλήρωσα» the office asked for the receipt only, and the client was shown the
    payment card with its code to copy again, the office's words under «Λεπτομέρειες», and a reminder to pay fell
    due. Asking for the evidence keeps the payment said made: no amount, code, «Πλήρωσα» or reminder to pay."""
    from apps.obligations.services import PROOF_NOTICE, instructions

    item, said = paid_payment(cast)
    detail = f"obligations/{item}/"
    assert ">Ζητήστε αποδεικτικό<" in html(
        cast, "admin", detail
    )  # offered to the office, beside «Δεν πληρώθηκε»
    note = "SYNTHETIC στείλτε την απόδειξη της τράπεζας"
    asked = office_act(cast, item, "proof", 1, note)
    assert asked.status_code == 200 and asked.json()["status"] == "proof", asked.content
    today = timezone.localtime().strftime("%d/%m")
    with tenant_context(cast.A.id):
        row = Obligation.objects.get(id=item)
        assert (row.status, row.revision, row.submitted_at) == (
            "proof",
            2,
            said,
        )  # «Πλήρωσα» stands, with its time
        assert instructions(row).endswith(f"\nΖητήθηκε αποδεικτικό πληρωμής ({today}): {note}")
        told = Notification.objects.get(
            event_key=f"obligation:{item}:r2:proof", recipient=cast.owner_a, channel="inapp"
        )
        assert told.action_text == PROOF_NOTICE and note not in told.action_text
    # The client's first page: something to do, in its own words, with what the office wrote, and no payment.
    first = cast.client("owner_a").get(cast.page(cast.A, ""))
    page = first.content.decode()
    assert [
        (line["label"], line["due"], line["amount"]) for line in first.context["calendar"]["pending"]
    ] == [("Αποδεικτικό πληρωμής", None, None)]
    assert (
        f"Ζητήθηκε αποδεικτικό πληρωμής ({today}): {note}" in page
        and "δεν χρειάζεται να πληρώσετε ξανά" in page
    )
    assert 'class="card payment"' not in page and "RF18" not in page and "1.234,56" not in page
    assert ">Πλήρωσα<" not in page and "data-copy-value" not in page
    # Its own page: what was said, what is asked, one button for it, and nothing to pay with.
    shown = html(cast, "owner_a", detail)
    assert "Δηλώθηκε η πληρωμή" in shown and note in shown and ">Έστειλα το αποδεικτικό<" in shown
    assert ">Πλήρωσα<" not in shown and "data-copy-value" not in shown and "Πώς πληρώνετε" not in shown
    assert "RF18" not in shown and "Ζητήθηκε αποδεικτικό" in shown
    # The office sees whose move it is, and may not ask twice; a page from before the request is refused.
    assert "Ζητήθηκε αποδεικτικό" in html(cast, "admin", "office/dates/")
    assert ">Ζητήστε αποδεικτικό<" not in html(cast, "admin", detail)
    assert post(cast, "owner_a", f"{detail}action/", {"action": "submit", "revision": 1}).status_code == 409
    # The next reminder cycle: nothing asks the client to pay.
    assert reminded(cast, item, monkeypatch) == set()
    # «Έστειλα το αποδεικτικό» hands it back to the office, the payment still said made when it was.
    sent = post(cast, "owner_a", f"{detail}action/", {"action": "submit", "revision": 2})
    assert sent.status_code == 200 and sent.json()["status"] == "received", sent.content
    with tenant_context(cast.A.id):
        row = Obligation.objects.get(id=item)
        assert (row.status, row.submitted_at) == ("received", said)
        assert list(
            AuditEvent.objects.filter(object_id=item, event__startswith="obligation.")
            .order_by("sequence")
            .values_list("event", flat=True)
        )[-3:] == ["obligation.submit", "obligation.proof", "obligation.evidence"]
        assert Notification.objects.filter(
            event_key=f"obligation:{item}:submit:2", recipient=cast.admin, channel="inapp"
        ).exists()
    assert office_act(cast, item, "complete", 2).json()["status"] == "complete"


def test_once_the_evidence_is_sent_the_payments_page_asks_for_no_money_until_the_office_asks_again(
    cast, monkeypatch
):
    """«Έστειλα το αποδεικτικό» returned the client to the payment's page, which
    showed the amount, the code to copy and «Πλήρωσα» again, as before the evidence was asked: the status is
    "received" in both. The page asks for money only while the payment is asked for."""
    from apps.obligations.services import PAYMENT_TEXT

    item, said = paid_payment(cast)
    detail = f"obligations/{item}/"

    def client():
        shown = html(cast, "owner_a", detail)
        return {
            "code": "data-copy-value" in shown,
            "paid": ">Πλήρωσα<" in shown,
            "how": "Πώς πληρώνετε" in shown,
            "evidence": ">Έστειλα το αποδεικτικό<" in shown,
        }

    def asks_to_pay(who):
        """Whether the payment's page and the calendar file tell this person to pay with the code and press
        «Πλήρωσα»: the standard sentence, which the office did not write."""
        file = cast.client(who).get(cast.page(cast.A, "calendar.ics")).content.decode().replace("\r\n ", "")
        return PAYMENT_TEXT in html(cast, who, detail), "Πληρώστε το ποσό" in file

    # Said paid, nothing else asked: nothing on the page or in the file asks for the money again.
    assert client() == {"code": False, "paid": False, "how": False, "evidence": False}
    assert asks_to_pay("owner_a") == (False, False) and asks_to_pay("admin") == (True, True)
    assert office_act(cast, item, "proof", 1, "SYNTHETIC στείλτε την απόδειξη").json()["status"] == "proof"
    assert client() == {"code": False, "paid": False, "how": False, "evidence": True}
    assert asks_to_pay("owner_a") == (False, False) and asks_to_pay("admin") == (True, True)
    lead = html(cast, "owner_a", detail).split('<p class="lead preserve">')[1].split("</p>")[0]
    assert lead.startswith("Ζητήθηκε αποδεικτικό πληρωμής (") and lead.endswith(
        "): SYNTHETIC στείλτε την απόδειξη"
    )
    sent = post(cast, "owner_a", f"{detail}action/", {"action": "submit", "revision": 2})
    assert sent.status_code == 200 and sent.json()["status"] == "received"
    # The page the client comes back to: what was said and sent, and nothing to pay with.
    assert client() == {"code": False, "paid": False, "how": False, "evidence": False}
    assert asks_to_pay("owner_a") == (False, False) and asks_to_pay("admin") == (True, True)
    shown = html(cast, "owner_a", detail)
    assert "Δηλώθηκε η πληρωμή" in shown and "Στάλθηκε το αποδεικτικό: " in shown
    assert "δεν χρειάζεται να πληρώσετε ξανά" in shown and "RF18" not in shown and "1.234,56" not in shown
    with tenant_context(cast.A.id):
        row = Obligation.objects.get(id=item)
        assert (row.status, row.submitted_at) == ("received", said) and row.proof_sent_at is not None
    first = cast.client("owner_a").get(cast.page(cast.A, its_day())).content.decode()
    assert 'class="card payment"' not in first and "RF18" not in first  # nor on the first page
    assert reminded(cast, item, monkeypatch) == set()  # and no reminder to pay
    # The office reads the same state with the payment's details, which it checks the evidence against.
    desk = html(cast, "admin", detail)
    assert "Στάλθηκε το αποδεικτικό: " in desk and "data-copy-value" in desk and "RF18" in desk
    assert ">Ζητήστε αποδεικτικό<" in desk and ">Επαληθεύτηκε — ολοκλήρωση<" in desk
    # A press of the page from before changes nothing.
    assert post(cast, "owner_a", f"{detail}action/", {"action": "submit", "revision": 2}).status_code == 200
    with tenant_context(cast.A.id):
        assert Obligation.objects.get(id=item).proof_sent_at == row.proof_sent_at
    # Verified: still nothing to pay with.
    assert office_act(cast, item, "complete", 2).json()["status"] == "complete"
    assert client() == {"code": False, "paid": False, "how": False, "evidence": False}
    # Only the office's own «Δεν πληρώθηκε: ζητήστε ξανά πληρωμή» brings the payment back.
    assert office_act(cast, item, "reopen", 2, "SYNTHETIC δεν πιστώθηκε").json()["status"] == "open"
    assert client() == {"code": True, "paid": True, "how": True, "evidence": False}
    assert asks_to_pay("owner_a") == (True, True)  # with its words to pay
    with tenant_context(cast.A.id):
        assert Obligation.objects.get(id=item).proof_sent_at is None
    assert "Στάλθηκε το αποδεικτικό" not in html(cast, "owner_a", detail)
    # Asked for the evidence a second time, the first sending no longer reads as the answer.
    other, _said = paid_payment(cast)
    assert office_act(cast, other, "proof", 1).json()["status"] == "proof"
    assert post(cast, "owner_a", f"obligations/{other}/action/", {"action": "submit", "revision": 2}).json()[
        "status"
    ] == ("received")
    assert office_act(cast, other, "proof", 2).json()["status"] == "proof"
    again = html(cast, "owner_a", f"obligations/{other}/")
    assert ">Έστειλα το αποδεικτικό<" in again and "Στάλθηκε το αποδεικτικό" not in again
    # What the office wrote itself for a payment is its own words: they stay, the request for the evidence under them.
    own = "SYNTHETIC ο ΦΠΑ του Νοεμβρίου, όπως συμφωνήσαμε"
    third, _said = paid_payment(cast, action_text=own)
    assert office_act(cast, third, "proof", 1, "SYNTHETIC ποιο αποδεικτικό").json()["status"] == "proof"
    lead = (
        html(cast, "owner_a", f"obligations/{third}/").split('<p class="lead preserve">')[1].split("</p>")[0]
    )
    assert lead.startswith(own + "\nΖητήθηκε αποδεικτικό πληρωμής (") and lead.endswith(
        "): SYNTHETIC ποιο αποδεικτικό"
    )


def test_asking_for_a_payment_again_is_its_own_act_and_the_card_says_why(cast, monkeypatch):
    """The payment card, its code and its reminders come back only when the office asks for the payment itself
    again, and the card then says why, not only the page under «Λεπτομέρειες»."""
    import re
    from apps.obligations.services import REOPENED_NOTICE, STILL_DUE_NOTICE, instructions

    item, _said = paid_payment(cast)
    assert ">Δεν πληρώθηκε: ζητήστε ξανά πληρωμή<" in html(cast, "admin", f"obligations/{item}/")
    note = "SYNTHETIC η τράπεζα επέστρεψε το ποσό"
    assert office_act(cast, item, "reopen", 1, note).json()["status"] == "open"
    today = timezone.localtime().strftime("%d/%m")
    with tenant_context(cast.A.id):
        told = Notification.objects.get(
            event_key=f"obligation:{item}:r2:reopened", recipient=cast.owner_a, channel="inapp"
        )
        assert told.action_text == STILL_DUE_NOTICE != REOPENED_NOTICE
    card = re.search(r'<article class="card payment">.*?</article>', html(cast, "owner_a", its_day()), re.S)[
        0
    ]
    assert f"Η πληρωμή εκκρεμεί ακόμη ({today}): {note}" in card
    assert 'data-copy-value="RF18539007547034"' in card and ">Πλήρωσα<" in card
    assert len(reminded(cast, item, monkeypatch)) == 1  # and it is reminded as a payment to make
    # From a request for evidence too: the office found the payment was never made.
    other, _said = paid_payment(cast)
    assert office_act(cast, other, "proof", 1).json()["status"] == "proof"
    assert office_act(cast, other, "reopen", 2, note).json()["status"] == "open"
    with tenant_context(cast.A.id):
        assert instructions(Obligation.objects.get(id=other)).endswith(
            f"Η πληρωμή εκκρεμεί ακόμη ({today}): {note}"
        )
    # A deadline that is no payment keeps its own words.
    plain = post(
        cast,
        "admin",
        "office/obligations/create/",
        {
            "title": "SYNTHETIC",
            "action_text": "SYNTHETIC",
            "due_date": (timezone.localdate() + timedelta(days=10)).isoformat(),
        },
    ).json()["id"]
    assert ">Χρειάζονται ακόμη στοιχεία<" in html(cast, "admin", f"obligations/{plain}/")
    assert office_act(cast, plain, "reopen", 1, note).json()["status"] == "open"
    with tenant_context(cast.A.id):
        assert instructions(Obligation.objects.get(id=plain)).endswith(f"Χρειάζονται ακόμη ({today}): {note}")
        assert (
            Notification.objects.get(
                event_key=f"obligation:{plain}:r2:reopened", recipient=cast.owner_a, channel="inapp"
            ).action_text
            == REOPENED_NOTICE
        )


def test_evidence_is_asked_only_by_the_office_of_a_payment_said_made_and_its_notice_outlives_the_date(
    cast, monkeypatch
):
    """The request for evidence has its own rules. Only the office makes it, with what it needs written, of a
    payment the client said was made; its notice is no deadline's, so it still goes after the payment's date (when the
    office usually looks), and no more once the client answered."""
    from apps.notifications.services import should_cancel

    unpaid = payment(cast).json()["id"]
    assert (
        office_act(cast, unpaid, "proof", 1).json()["error"] == "invalid_obligation_action"
    )  # nothing said yet
    item, _said = paid_payment(cast)
    assert (
        post(
            cast, "owner_a", f"obligations/{item}/action/", {"action": "proof", "revision": 1, "note": "x"}
        ).status_code
        == 403
    )
    assert office_act(cast, item, "proof", 1, " ").json()["error"] == "verification_note_required"
    plain = post(
        cast,
        "admin",
        "office/obligations/create/",
        {
            "title": "SYNTHETIC",
            "action_text": "SYNTHETIC",
            "due_date": (timezone.localdate() + timedelta(days=10)).isoformat(),
        },
    ).json()["id"]
    assert (
        post(cast, "owner_a", f"obligations/{plain}/action/", {"action": "submit", "revision": 1}).status_code
        == 200
    )
    assert office_act(cast, plain, "proof", 1).json()["error"] == "invalid_obligation_action"  # no payment
    assert office_act(cast, item, "proof", 1).json()["status"] == "proof"
    assert office_act(cast, item, "proof", 2).json()["error"] == "invalid_obligation_action"  # asked already
    with tenant_context(cast.A.id):
        told = Notification.objects.get(
            event_key=f"obligation:{item}:r2:proof", recipient=cast.owner_a, channel="inapp"
        )
        due = Obligation.objects.get(id=item).due_at
        with monkeypatch.context() as clock:
            clock.setattr(timezone, "now", lambda: due + timedelta(days=2))
            assert not should_cancel(told)  # the date has passed: the request for evidence still stands
    # The office's script reads it among the deadlines not finished, in its own state.
    from tests.rules.test_office_api import api as office, key as office_key

    listed = office(office_key(cast, ["clients:read"])[1]).get(f"/api/office/clients/{world.AFM['A']}/")
    assert [row["status"] for row in listed.json()["deadlines"] if row["id"] == item] == ["proof"]
    assert (
        post(cast, "owner_a", f"obligations/{item}/action/", {"action": "submit", "revision": 2}).status_code
        == 200
    )
    with tenant_context(cast.A.id):
        assert should_cancel(told)  # answered while it waited (quiet hours): not sent


def test_a_wrong_code_or_amount_never_reaches_the_client(cast):
    with tenant_context(cast.A.id):
        before = Obligation.objects.count()
    assert payment(cast, code="RF19 5390 0754 7034").json()["error"] == "invalid_payment_code"
    assert payment(cast, amount="0").json()["error"] == "invalid_amount"
    assert payment(cast, category="crypto").json()["error"] == "invalid_payment_category"
    assert payment(cast, title="").status_code == 201  # the kind is its title then
    with tenant_context(cast.A.id):
        assert Obligation.objects.count() == before + 1 and Obligation.objects.filter(title="ΦΠΑ").exists()


# NUMBERS-06: ΦΜΥ and ΕΦΚΑ payments tell the payroll: only people with the payroll right see them ---------------------


def test_efka_and_fmy_payments_reach_only_the_payroll(cast):
    response = payment(cast, category="efka", title="Εισφορές Σεπτεμβρίου")
    assert response.status_code == 201, response.content
    item = response.json()["id"]
    with tenant_context(cast.A.id):
        assert Obligation.objects.get(id=item).right == "payroll"
        told = set(Notification.objects.filter(obligation_id=item).values_list("recipient_id", flat=True))
    assert cast.owner_a.id in told and cast.rep.id not in told
    assert "Εισφορές Σεπτεμβρίου" in html(cast, "owner_a", its_day())
    assert "Εισφορές Σεπτεμβρίου" not in html(cast, "rep", its_day())
    rep = cast.client("rep")
    assert rep.get(cast.page(cast.A, f"obligations/{item}/")).status_code == 404
    assert "Εισφορές".encode() not in rep.get(cast.page(cast.A, "calendar.ics")).content
    assert (
        post(cast, "rep", f"obligations/{item}/action/", {"action": "submit", "revision": 1}).status_code
        == 404
    )
    assert (
        post(cast, "rep", "messages/send/", {"body": "SYNTHETIC", "about": f"obligation:{item}"}).status_code
        == 409
    )
    asked = post(cast, "owner_a", "messages/send/", {"body": "SYNTHETIC", "about": f"obligation:{item}"})
    assert asked.status_code == 201
    with tenant_context(cast.A.id):
        assert "payroll" in Message.objects.get(id=asked.json()["id"]).audience_rights
        lock_audit_chain()
        assert alert_rights(raise_alert("obligation_overdue", "obligation", item, "r1")) == {
            "tasks",
            "payroll",
        }
    # The office's staff without the payroll right neither add nor see them, nor hear when the client paid.
    assert payment(cast, "clerk", category="fmy").json()["error"] == "payroll_right_required"
    office = html(cast, "clerk", "office/dates/")
    efka = '<option value="efka">Εισφορές ΕΦΚΑ</option>'
    assert (
        "Εισφορές Σεπτεμβρίου" not in office
        and efka not in office
        and efka in html(cast, "admin", "office/dates/")
    )
    assert (
        post(cast, "owner_a", f"obligations/{item}/action/", {"action": "submit", "revision": 1}).status_code
        == 200
    )
    with tenant_context(cast.A.id):
        heard = set(
            Notification.objects.filter(event_key__startswith=f"obligation:{item}:submit").values_list(
                "recipient_id", flat=True
            )
        )
    assert cast.admin.id in heard and cast.clerk.id not in heard


# NUMBERS-07: by month or by quarter, as the office sets the client; VAT provisional; income only once confirmed -----


def test_a_quarterly_client_sees_the_latest_quarter_and_the_year_so_far():
    rows = [
        row("2026-Q1", "100", "40", final=True),
        row("2026-Q2", "200", "50", final=True),
        row("2026-Q3", None, "70", vat="120.50"),
        row("2026-09", "9", "9"),
    ]  # a month left from before: not shown
    shown = kpis(rows, quarterly=True)
    current = shown["current"]
    assert current["title"] == "Γ΄ τρίμηνο 2026" and current["period"] == "Όλο το τρίμηνο"
    assert current["income"] is None and current["result"] is None and current["expenses"] == Decimal("70")
    assert current["vat"] == {"amount": Decimal("120.50"), "status": "Χρεωστικό"} and not current["final"]
    so_far = shown["so_far"]
    # The quarter whose income is not confirmed is named, and left out of both sums: they cover the same quarters.
    assert (so_far["income"], so_far["expenses"], so_far["result"]) == (
        Decimal("300"),
        Decimal("90"),
        Decimal("210"),
    )
    assert so_far["review"] == ["Γ΄ τρίμηνο 2026"] and so_far["period"] == "Α΄ – Γ΄ τρίμηνο 2026"
    assert shown["quarterly"] and kpis(rows)["current"]["title"] == "Σεπτέμβριος 2026"
    partial = kpis([row("2026-Q4", "5", "1", as_of=date(2026, 11, 15), vat="-30")], quarterly=True)["current"]
    assert partial["period"] == "1/10 – 15/11/2026" and partial["vat"]["status"] == "Πιστωτικό"
    assert partial["vat"]["amount"] == Decimal("30")


def test_a_quarterly_year_quarter_by_quarter():
    rows = [row("2025-Q1", "100", "60", vat="10"), row("2025-Q3", None, "5"), row("2026-Q1", "1", "1")]
    past = year_table(rows, 2025, date(2026, 5, 2), quarterly=True)
    assert [q["name"] for q in past["months"]] == ["Α΄ τρίμηνο", "Β΄ τρίμηνο", "Γ΄ τρίμηνο", "Δ΄ τρίμηνο"]
    assert (
        past["missing"] == 2
        and past["review"] == 1
        and past["vat"]
        and past["total"]["income"] == Decimal("100")
    )
    assert past["months"][2]["result"] is None and past["months"][0]["vat"]["status"] == "Χρεωστικό"
    now = year_table(rows, 2026, date(2026, 5, 2), quarterly=True)
    assert [q["name"] for q in now["months"]] == ["Α΄ τρίμηνο"] and now["missing"] == 0 and not now["vat"]


def test_the_office_sets_a_client_to_quarters_and_the_client_sees_them(cast):
    year = timezone.localdate().year - 1
    assert figures(cast, "owner_a", action="period", figures_period="quarter").status_code == 403
    assert figures(cast, action="period", figures_period="week").json()["error"] == "invalid_figures_period"
    set_ = figures(cast, action="period", figures_period="quarter")
    assert (
        set_.status_code == 200 and set_.json()["message"] == "Τα νούμερα του πελάτη είναι πλέον ανά τρίμηνο."
    )
    assert figures(cast, month=f"{year}-03", income="1", expenses="1").json()["error"] == "figures_by_quarter"
    assert figures(cast, month=f"{year}-Q2", income="1.000", expenses="400", vat="-50").status_code == 201
    assert api(cast, [{"quarter": f"{year}-Q3", "expenses": "300", "vat": "210.40"}]).json()["months"] == [
        {"month": f"{year}-Q3", "status": "saved", "final": False}
    ]
    page = html(cast, "owner_a", "")
    assert f"Γ΄ τρίμηνο {year}" in page and "Σε έλεγχο" in page and "Όλα τα τρίμηνα" in page
    assert '210,40 €</span> <span class="vat-word">χρεωστικό</span>' in page and "Προσωρινή ενημέρωση" in page
    # Beside the quarter before: its income, and the expenses' change between the two whole quarters.
    assert f"Β΄ τρίμηνο {year}" in page and "1.000,00 €" in page and "−25,0%" in page
    numbers = html(cast, "owner_a", f"numbers/?year={year}")
    assert (
        f"Χρήση {year}, τρίμηνο με τρίμηνο" in numbers
        and "Πιστωτικό" in numbers
        and '<th scope="col">ΦΠΑ</th>' in numbers
    )
    office = html(cast, "admin", "office/numbers/")
    assert "Νούμερα τριμήνου" in office and f"Β΄ τρίμηνο {year}" in office and "σε έλεγχο" in office
    with tenant_context(cast.A.id):
        third = MonthFigures.objects.get(month=f"{year}-Q3")
        assert third.income is None and third.vat == Decimal("210.40") and third.source == "mydata"
        assert AuditEvent.objects.filter(event="settings.figures_period").count() == 1
    # Back to months: the quarters stay, and a quarter is refused now.
    assert figures(cast, action="period", figures_period="month").status_code == 200
    assert api(cast, [{"quarter": f"{year}-Q4", "expenses": "1"}]).json()["error"] == "figures_by_month"
    assert "Γ΄ τρίμηνο" not in html(cast, "owner_a", "")


# Three months on the first page were decrypted 73 times, once for every amount read
# ----------


def decryptions(monkeypatch):
    """Counts the figures decrypted from here on (apps/numbers/models.py reads them through decrypt_text)."""
    from apps.numbers import models

    seen, real = [], models.decrypt_text
    monkeypatch.setattr(models, "decrypt_text", lambda *a, **k: seen.append(a[1]) or real(*a, **k))
    return seen


def test_a_periods_figures_are_decoded_once_for_each_row_read_and_again_after_a_change(cast, monkeypatch):
    year = timezone.localdate().year - 1
    months = [
        {"month": f"{year}-{m:02d}", "income": f"{m}000.00", "expenses": f"{m}00.00", "vat": f"{m}0.00"}
        for m in (1, 2, 3)
    ]
    assert api(cast, months).status_code == 200
    seen = decryptions(monkeypatch)
    first = html(cast, "owner_a", "")
    assert "3.000,00" in first or "6.000,00" in first  # the figures are on the page
    assert len(seen) <= 6, len(
        seen
    )  # each month once for each of the page's two readings, not once per amount
    office = len(seen)
    html(cast, "admin", "office/numbers/")
    assert len(seen) - office <= 3, len(seen) - office
    with tenant_context(cast.A.id):
        item = MonthFigures.objects.get(month=f"{year}-01")
        before = len(seen)
        assert (item.income, item.expenses, item.vat, item.result) == (
            Decimal("1000.00"),
            Decimal("100.00"),
            Decimal("10.00"),
            Decimal("900.00"),
        )
        assert item.seen and len(seen) - before == 1
    # Changed by the office's systems: the row held from before reads the new figures once it is read again, and the
    # same row given other figures reads those.
    changed = [{"month": f"{year}-01", "income": "1500.00", "expenses": "100.00", "vat": "10.00"}]
    assert api(cast, changed).status_code == 200
    with tenant_context(cast.A.id):
        assert item.income == Decimal("1000.00")  # as it was read
        with pytest.raises(TypeError):
            item._amounts()["income"] = Decimal("0.00")  # immutable cached view
        item.refresh_from_db()
        assert (item.income, item.result) == (Decimal("1500.00"), Decimal("1400.00"))
        other = MonthFigures.objects.get(month=f"{year}-02")
        item.figures_enc = other.figures_enc
        item.id = other.id
        assert item.income == Decimal("2000.00")
    assert "1.500,00" in html(cast, "admin", "office/numbers/")
