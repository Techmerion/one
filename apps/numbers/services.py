import hmac
import json
import uuid
from core.errors import DomainError
from core.runtime import decrypt_text, encrypt_text
from core.tenancy import current_scope
from .models import Dataset


def import_published(submission, version):
    """Figures were parsed from the export at scan time (outside the business lock); this only records them."""
    metadata = json.loads(
        decrypt_text(submission.metadata_enc, "submission", submission.business_id, submission.id) or "{}"
    )
    if not metadata.get("mapping"):
        return None
    figures = json.loads(
        decrypt_text(submission.figures_enc, "submission-figures", submission.business_id, submission.id)
        or "null"
    )
    if figures is None:
        raise DomainError("numbers_not_prepared", status=409)
    source = metadata.get("numbers_source", "automation")
    dataset = Dataset(
        title=version.display_title,
        source=source,
        period=submission.period,
        version=version,
        source_sha256=submission.document.sha256,
    )
    dataset.business_id = current_scope().business_id
    dataset.figures_enc = encrypt_text(
        json.dumps(figures, ensure_ascii=False), "dataset-figures", dataset.business_id, dataset.id
    )
    dataset.save()
    return dataset


def quarterly():
    """Whether the office set this client's numbers to quarters; by month otherwise."""
    from apps.businesses.models import BusinessSettings

    return BusinessSettings.objects.filter(figures_period="quarter").exists()


def set_figures_period(value, actor):
    """The office sets the client's numbers by month or by quarter, on the client's page or through the office API for
    many clients. The periods already there stay; the client sees those of the kind set.
    (value, whether it changed)."""
    from apps.audit.services import record
    from apps.businesses.models import BusinessSettings

    if value not in ("month", "quarter"):
        raise DomainError("invalid_figures_period", "Διαλέξτε μήνα ή τρίμηνο.")
    flags, _ = BusinessSettings.objects.select_for_update().get_or_create()
    if flags.figures_period != value:
        flags.figures_period = value
        flags.save(update_fields=["figures_period", "updated_at"])
        record("settings.figures_period", flags.id, actor, {"figures_period": value})
        return value, True
    return value, False


def save_month(data, actor=None, source="office", credential=None):
    """One month's income and expenses, from the office's form or from the office's own systems through
    api/figures/. What the office entered is changed only by the office: figures sent for such a
    month are left as they are and reported as kept, and the same figures sent again are not saved again ("unchanged":
    a system may send its months every day, and without `as_of` they keep their date); figures as of an earlier day
    than those kept are not saved either ("older": a retry from before them). Only the office marks a month final.
    `as_of` is the last day the figures cover, by default the month's end or today. A quarter ("2026-Q3", as `month` or
    `quarter`) for a client the office set to quarters, and only for such a client. Income left out is income not
    confirmed yet: the client sees the period without it. `vat`, optional, is the period's VAT, to pay when positive, a
    credit below zero. `income_vat` and `expenses_vat`, each optional, are the VAT of the period's income and of its
    expenses as the office's quarterly report shows them; the client reads the second as information, never as VAT it
    may deduct. `report`, optional, from the office's systems: the SHA-256 of the report file these figures were read
    from, sent for this period, and with it `delivery`, the id that file's sending was answered with. The figures then
    follow that exact delivery (publishing.report_of): while it is in its checks they wait with it ("pending") and
    reach the first page when it is published (apply_held); once a later report of the deliverable took its place they
    are not saved ("superseded"), nor those of a report the office withdrew ("withdrawn") or the checks stopped
    ("rejected"). A report has one set of figures: another set naming the same delivery is refused.
    Otherwise the first page could show figures beside a report that does not say them: late ones of a report already
    corrected, those of a refused copy or of a correction whose check failed, or others sent with an unchanged one."""
    import re
    from django.utils import timezone
    from django.utils.dateparse import parse_date
    from apps.audit.services import record
    from core.validation import euro_amount
    from .kpis import first_day, last_day
    from .models import MonthFigures

    month = str(data.get("quarter") or data.get("month") or "")
    today = timezone.localdate()
    if quarterly():
        if re.fullmatch(r"20\d{2}-(0[1-9]|1[0-2])", month):
            raise DomainError(
                "figures_by_quarter", "Ο πελάτης έχει νούμερα ανά τρίμηνο: στείλτε τρίμηνο, π.χ. 2026-Q3."
            )
        if not re.fullmatch(r"20\d{2}-Q[1-4]", month):
            raise DomainError("invalid_month", "Διαλέξτε τρίμηνο.")
        if month > f"{today.year}-Q{(today.month - 1) // 3 + 1}":
            raise DomainError("future_month", "Το τρίμηνο δεν έχει αρχίσει ακόμη.")
    else:
        if re.fullmatch(r"20\d{2}-Q[1-4]", month):
            raise DomainError(
                "figures_by_month", "Ο πελάτης έχει νούμερα ανά μήνα: στείλτε μήνα, π.χ. 2026-09."
            )
        if not re.fullmatch(r"20\d{2}-(0[1-9]|1[0-2])", month):
            raise DomainError("invalid_month", "Διαλέξτε μήνα.")
        if month > f"{today:%Y-%m}":
            raise DomainError("future_month", "Ο μήνας δεν έχει αρχίσει ακόμη.")
    income = None if data.get("income") in (None, "") else euro_amount(data.get("income"))
    expenses = euro_amount(data.get("expenses"))
    vat = None if data.get("vat") in (None, "") else euro_amount(data.get("vat"), negative=True)
    # Credit notes can turn a period's VAT of income or of expenses below zero, so both may be negative.
    income_vat, expenses_vat = (
        None if data.get(name) in (None, "") else euro_amount(data.get(name), negative=True)
        for name in ("income_vat", "expenses_vat")
    )
    end = min(last_day(month), today)
    try:
        as_of = parse_date(str(data.get("as_of") or "")) if data.get("as_of") else end
    except ValueError:  # well formed and no day of the calendar: refused in words like the rest
        as_of = None
    if not as_of or as_of < first_day(month) or as_of > end:
        raise DomainError(
            "invalid_as_of", "Η ημερομηνία πρέπει να είναι μέσα στην περίοδο και όχι μετά από σήμερα."
        )
    report, delivery = data.get("report"), data.get("delivery")
    if source == "office":
        report = delivery = None  # the office's own form names no report
    if report in (None, ""):
        if delivery not in (None, ""):
            raise DomainError(
                "report_required",
                "Μαζί με το `delivery` στείλτε και το `report`, το SHA-256 του αρχείου της αναφοράς.",
            )
        report = delivery = None
    elif not isinstance(report, str) or not re.fullmatch(r"[0-9a-f]{64}", report):
        raise DomainError(
            "invalid_report", "Το `report` είναι το SHA-256 του αρχείου της αναφοράς: 64 δεκαεξαδικά ψηφία."
        )
    if delivery in (None, ""):
        delivery = None
    else:
        try:
            delivery = uuid.UUID(delivery) if isinstance(delivery, str) else None
        except ValueError:
            delivery = None
        if delivery is None:
            raise DomainError(
                "invalid_delivery",
                "Το `delivery` είναι το id με το οποίο απαντήθηκε η αποστολή του αρχείου της αναφοράς.",
            )
    values = (income, expenses, vat, income_vat, expenses_vat)
    dated = bool(data.get("as_of"))
    item = MonthFigures.objects.select_for_update().filter(month=month).first()
    came = None
    if report:
        from apps.publishing.services import figures_place, report_of

        came = report_of(report, month, delivery)
        place = figures_place(came)
        if place not in ("published", "pending"):
            return item or MonthFigures(month=month), place
        key = _figures_key(came, values)
        if came.month_key and not hmac.compare_digest(came.month_key, key):
            raise DomainError("report_figures_differ", FIGURES_DIFFER, 409)
        if place == "pending":
            if not came.month_key:
                held = {
                    "month": month,
                    "values": [None if value is None else str(value) for value in values],
                    "as_of": as_of.isoformat(),
                    "dated": dated,
                    "source": source,
                }
                came.month_enc = encrypt_text(
                    json.dumps(held, separators=(",", ":")), "submission-month", came.business_id, came.id
                )
                came.month_key = key
                came.save(update_fields=["month_enc", "month_key", "updated_at"])
                record(
                    "figures.held",
                    came.id,
                    actor,
                    {
                        "month": month,
                        "source": source,
                        **({"credential": str(credential.id)} if credential else {}),
                    },
                    actor_kind="person" if actor else "service",
                )
            return item or MonthFigures(month=month), "pending"
        if not came.month_key and not came.document.purged_at:
            # The set this report came with, kept while its file is on the server (publishing.forget_words).
            came.month_key = key
            came.save(update_fields=["month_key", "updated_at"])
    return _settle(
        item,
        month,
        values,
        as_of,
        dated,
        source,
        came,
        final=source == "office" and data.get("final") in (True, "true", "on", "1"),
        actor=actor,
        actor_kind="person" if actor else "service",
        credential=credential,
    )


FIGURES_DIFFER = (
    "Με αυτή την αναφορά ήρθαν ήδη άλλα νούμερα για την περίοδο. Τα νούμερα μιας αναφοράς δεν αλλάζουν: "
    "αν άλλαξαν, στείλτε τη διορθωμένη αναφορά με τα δικά της."
)


def _figures_key(delivery, values):
    """A keyed digest of the figures that came with a delivery: enough to know the same set again, and nothing of
    the amounts to someone who reads the table (as core.sending)."""
    from django.conf import settings
    from core.crypto import token_digest

    named = [str(delivery.business_id), str(delivery.id), *[None if v is None else str(v) for v in values]]
    return token_digest(settings.TOKEN_PEPPER, json.dumps(named), "report-figures")


def _settle(
    item,
    month,
    values,
    as_of,
    dated,
    source,
    came,
    final=False,
    actor=None,
    actor_kind="service",
    credential=None,
):
    """Under the client's lock, with the period's row locked: what becomes of a period's figures, (row, outcome).
    `came`: the delivery they came with, the client's current report (save_month, apply_held), or None."""
    from apps.audit.services import record
    from .models import MonthFigures

    if item and (item.final or item.source == "office") and source != "office":
        return item, "kept"
    if came is not None and item and item.report_id and item.report_id != came.id:
        from apps.publishing.models import Submission

        if Submission.objects.filter(id=item.report_id, sequence__gt=came.sequence).exists():
            # The figures on the page came with a delivery after this one (of another deliverable: within one, this
            # delivery would no longer be the current report).
            return item, "superseded"
    if (
        item
        and source != "office"
        and (item.income, item.expenses, item.vat, item.income_vat, item.expenses_vat) == values
        and (item.as_of == as_of or not dated)
    ):
        if came is not None and item.report_id != came.id:
            item.report = came  # the same amounts, now those of this report
            item.save(update_fields=["report", "updated_at"])
        return item, "unchanged"  # sent again without a date, the same figures keep theirs
    if came is None and item and source != "office" and dated and item.as_of and as_of < item.as_of:
        # Figures as of an earlier day than those kept: a retry from before them. Those that came with a
        # report follow their report's place instead, whatever their dates.
        return item, "older"
    income, expenses, vat, income_vat, expenses_vat = values
    item = item or MonthFigures(month=month)
    item.business_id = item.business_id or current_scope().business_id
    payload = json.dumps(
        {
            "income": None if income is None else str(income),
            "expenses": str(expenses),
            "vat": None if vat is None else str(vat),
            # Written only where given: a period without them is stored as it always was.
            **({} if income_vat is None else {"income_vat": str(income_vat)}),
            **({} if expenses_vat is None else {"expenses_vat": str(expenses_vat)}),
        },
        separators=(",", ":"),
    )
    item.figures_enc = encrypt_text(payload, "month-figures", item.business_id, item.id)
    item.as_of, item.source, item.final, item.report = as_of, source, final, came
    item.save()
    record(
        "figures.saved",
        item.id,
        actor,
        {
            "month": month,
            "source": source,
            "final": item.final,
            **({"credential": str(credential.id)} if credential else {}),
            **({"report": str(came.id)} if came is not None else {}),
        },
        actor_kind=actor_kind,
    )
    return item, "saved"


def apply_held(submission):
    """In publishing.publish, under the client's lock, once `submission` is the client's current report: the period's
    figures that waited with it reach the first page with it, by the rules of figures that arrive for a published
    report (what the office typed or marked final stays). Nothing is kept twice: the sealed copy goes, the digest of
    the set stays with the delivery. Returns the outcome, None when nothing waited; "kept" only where the office's
    own figures say otherwise than the report's (publish tells the office: the send had answered "pending")."""
    from decimal import Decimal
    from django.utils.dateparse import parse_date
    from .models import MonthFigures

    if not submission.month_enc:
        return None
    held = json.loads(
        decrypt_text(submission.month_enc, "submission-month", submission.business_id, submission.id)
    )
    submission.month_enc = b""
    submission.save(update_fields=["month_enc", "updated_at"])
    item = MonthFigures.objects.select_for_update().filter(month=held["month"]).first()
    values = tuple(None if value is None else Decimal(value) for value in held["values"])
    row, outcome = _settle(
        item,
        held["month"],
        values,
        parse_date(held["as_of"]),
        held["dated"],
        held["source"],
        submission,
        actor_kind="automation",
    )
    if outcome == "kept" and (row.income, row.expenses, row.vat, row.income_vat, row.expenses_vat) == values:
        return "unchanged"  # the office's own say what the report's say: nothing differs beside it
    return outcome


def came_with(delivery, figures, actor=None, credential=None, refused=None):
    """In the call that brought a report file, under the client's lock and in its transaction (the office's key:
    core/office_api.py send_file; an automation's: core/views.py import_api): the period's figures sent in that same
    call (`figures` in the file's metadata) follow that delivery as `report` and `delivery` name it to save_month.
    Returns save_month's word for them. Figures that cannot be taken are answered {"error", "message"} instead, and
    nothing of them is kept: the file stays, as when they came in a call of their own (a client on months still gets
    its quarterly report). `refused`: a DomainError the caller already has for them (a key that may not send numbers).

    One call, one transaction: a connection that drops leaves both or neither, never a correction published without
    its figures."""
    from django.db import transaction
    from core.http import NOT_DONE

    try:
        if refused is not None:
            raise refused
        if not isinstance(figures, dict):
            raise DomainError(
                "invalid_figures",
                "Τα `figures` είναι τα νούμερα της περιόδου της αναφοράς, "
                'π.χ. {"income": "1234.56", "expenses": "789.00"}.',
            )
        if delivery.document.kind == "bank" or delivery.deliverable.right != "reports":
            raise DomainError(
                "figures_need_a_report",
                "Νούμερα περιόδου συνοδεύουν μόνο αναφορά: όχι αρχείο του τραπεζικού φακέλου ή της μισθοδοσίας.",
            )
        named = str(figures.get("quarter") or figures.get("month") or "")
        if named and named != delivery.period:
            raise DomainError(
                "figures_of_another_period", "Τα νούμερα είναι άλλης περιόδου από την αναφορά που συνοδεύουν."
            )
        data = {
            name: value
            for name, value in figures.items()
            if name not in ("quarter", "month", "report", "delivery")
        }
        data.update(month=delivery.period, report=delivery.expected_sha256, delivery=str(delivery.id))
        with transaction.atomic():  # whatever a refusal had begun is undone, and the file's own step goes on
            _row, outcome = save_month(data, actor, source="mydata", credential=credential)
        return outcome
    except DomainError as error:
        return {"error": error.code, "message": NOT_DONE if error.message == error.code else error.message}


def leave_with(reports, reason, actor=None):
    """Under the client's lock: the figures on the first page that came with one of `reports` (deliveries, a query or
    their ids) leave it, because that report is no longer the client's: another took its place and brought none of
    its own (publishing.publish, "report_replaced"), or the office withdrew it (publishing.withdraw,
    "report_withdrawn"). What the office typed or marked final is the office's and stays, as everywhere. Returns the
    periods that left; the trail keeps each with its reason and never an amount.

    So the first page never shows the figures of a report that was replaced or withdrawn."""
    from apps.audit.services import record
    from .models import MonthFigures

    left = []
    rows = MonthFigures.objects.select_for_update().filter(report_id__in=reports, final=False)
    for row in rows.exclude(source="office"):
        record(
            "figures.removed",
            row.id,
            actor,
            {"month": row.month, "reason": reason, "report": str(row.report_id)},
            actor_kind="person" if actor else "automation",
        )
        left.append(row.month)
        row.delete()
    return left


FIGURES_CHANGED = (
    "Τα νούμερα αυτής της περιόδου άλλαξαν αφότου ανοίξατε τη σελίδα. "
    "Ανανεώστε τη σελίδα, ελέγξτε τα νέα νούμερα και πατήστε ξανά «Οριστικοποίηση»."
)


def finalize_month(month, actor, seen):
    """The office checked a month as its page showed it (its own figures or the sync's): the client reads «Οριστικά».
    `seen`: the mark of the figures on that page (MonthFigures.seen), read again under the row's lock. Figures a sync
    changed after the page was opened stay provisional until someone checks them on a fresh page: a page showing 120
    once marked a synced 780 final."""
    import hmac
    from apps.audit.services import record
    from .models import MonthFigures

    item = MonthFigures.objects.select_for_update().filter(month=str(month or "")).first()
    if not item:
        raise DomainError("month_not_found", "Δεν υπάρχουν νούμερα για αυτόν τον μήνα.", 404)
    if not isinstance(seen, str) or not hmac.compare_digest(seen.encode(), item.seen.encode()):
        raise DomainError("figures_changed", FIGURES_CHANGED, 409)
    if item.final:
        return item
    item.final = True
    item.save(update_fields=["final", "updated_at"])
    record("figures.finalized", item.id, actor, {"month": item.month, "source": item.source})
    return item
