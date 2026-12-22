"""The calendar on the client's first page (and later that day: "a literal calendar so that he can check all the dates,
and with red, he can see what needs to be done", with under it "what is pending, or like what they need to do, or what
you are asking them"). One month as a grid; a day that holds something for the client is marked red and opens what is
due on it; `pending` is the same things as one short list, each line saying what it is and by when. Nothing here
decides what a person may see: the lists come from the same calls the first page always made
(obligations.services.visible, the document requests' current(), the person's own approvals and the decisions waiting),
and only their place changes.

Where each thing stands: on its date; on today once that date has passed, or when it has none (a requested document
without a date, an approval, a decision), because that is the day it is waiting on."""

import calendar as month_days
from datetime import date

from django.utils import timezone

from apps.numbers.kpis import MONTHS, key, parts, shift

WEEKDAYS = (
    ("Δε", "Δευτέρα"),
    ("Τρ", "Τρίτη"),
    ("Τε", "Τετάρτη"),
    ("Πε", "Πέμπτη"),
    ("Πα", "Παρασκευή"),
    ("Σα", "Σάββατο"),
    ("Κυ", "Κυριακή"),
)
MONTHS_OF = [
    "Ιανουαρίου",
    "Φεβρουαρίου",
    "Μαρτίου",
    "Απριλίου",
    "Μαΐου",
    "Ιουνίου",
    "Ιουλίου",
    "Αυγούστου",
    "Σεπτεμβρίου",
    "Οκτωβρίου",
    "Νοεμβρίου",
    "Δεκεμβρίου",
]
KINDS = ("payments", "needs", "proofs", "office", "requests", "approvals", "decisions")
# What each line of the list under the calendar is called, in the client's words (never «Τι χρειάζεται το γραφείο»).
LABELS = {
    "payments": "Πληρωμή",
    "needs": "Προθεσμία",
    "proofs": "Αποδεικτικό πληρωμής",
    "requests": "Έγγραφο που σας ζητήσαμε",
    "approvals": "Χρειάζεται την έγκρισή σας",
    "decisions": "Χρειάζεται την επιβεβαίωσή σας",
}
BACK, AHEAD = 12, 24  # the months the calendar turns back and ahead of this one


def stands_on(due_at, today):
    """The day something still open stands on: its date, or today when it has none or it has passed."""
    return max(timezone.localtime(due_at).date(), today) if due_at else today


def _month(value, today):
    """A month asked for in the address, within the calendar's reach; this month otherwise."""
    this = key(today.year, today.month)
    value = str(value or "")
    if len(value) == 7 and value[:4].isdigit() and value[4] == "-" and value[5:].isdigit():
        if 1 <= int(value[5:]) <= 12 and shift(this, -BACK) <= value <= shift(this, AHEAD):
            return value
    return this


def _day(value):
    try:
        return date.fromisoformat(str(value or ""))
    except ValueError:
        return None


def named(day):
    """«18 Δεκεμβρίου 2026»."""
    return f"{day.day} {MONTHS_OF[day.month - 1]} {day.year}"


def agenda(today, month=None, day=None, obligations=(), requests=(), approvals=(), decisions=()):
    """The month to show, as weeks of days, and each marked day's own lists (payments to make, other things the client
    is asked for, payments said made whose evidence the office asks for, what the office now holds, requested
    documents, approvals, decisions). `day` opens that day and its
    month; without it, or when nothing stands on it any more (a notice's link grown old), no day is open and the page
    shows `pending`: everything that waits for the client, soonest first, as lines of (what it is, its title, by
    when). A day's `todo` counts what waits for the client on it (what the office now holds does not). `next` is the
    first marked day after the month shown, said under an empty month."""
    days, pending = {}, []

    def put(on, kind, item, late=False, due=None, amount=None):
        entry = days.setdefault(
            on,
            {name: [] for name in KINDS}
            | {"date": on, "name": named(on), "count": 0, "todo": 0, "late": False},
        )
        entry[kind].append(item)
        entry["count"] += 1
        entry["late"] = entry["late"] or late
        if kind in LABELS:
            entry["todo"] += 1
            pending.append(
                {
                    "kind": kind,
                    "label": LABELS[kind],
                    "title": item.title,
                    "day": on,
                    "due": due,
                    "late": late,
                    "amount": amount,
                }
            )

    now = timezone.now()
    for item in obligations:
        if item.status == "proof":
            # Said paid, and the office asks for the evidence: the client's to do, today, and never shown as a
            # payment to make, with a date to pay by or an amount.
            put(today, "proofs", item)
            continue
        mine = item.status == "open"
        kind = ("payments" if item.payment else "needs") if mine else "office"
        put(
            stands_on(item.due_at, today),
            kind,
            item,
            late=mine and item.due_at < now,
            due=timezone.localtime(item.due_at).date(),
            amount=item.payment.get("amount") if mine and item.payment else None,
        )
    for line in requests:
        put(
            stands_on(line.due_at, today),
            "requests",
            line,
            late=line.late,
            due=timezone.localtime(line.due_at).date() if line.due_at else None,
        )
    for item in approvals:
        put(today, "approvals", item)
    for item in decisions:
        put(today, "decisions", item)

    chosen = _day(day)
    if chosen not in days:
        chosen = None
    shown = _month(chosen.strftime("%Y-%m") if chosen else month, today)
    year, number = parts(shown)
    if chosen and (chosen.year, chosen.month) != (year, number):
        chosen = None  # a day beyond the calendar's reach
    marked = sorted(d for d in days if (d.year, d.month) == (year, number))
    weeks = [
        [
            None
            if not n
            else {
                "date": date(year, number, n),
                "name": named(date(year, number, n)),
                "number": n,
                "today": date(year, number, n) == today,
                "open": date(year, number, n) == chosen,
                **{
                    name: days.get(date(year, number, n), {}).get(name, 0 if name == "count" else False)
                    for name in ("count", "todo", "late")
                },
            }
            for n in week
        ]
        for week in month_days.Calendar(firstweekday=0).monthdayscalendar(year, number)
    ]
    this = key(today.year, today.month)
    later = sorted(d for d in days if (d.year, d.month) > (year, number))
    return {
        "month": shown,
        "today": today,
        "title": f"{MONTHS[number - 1]} {year}",
        "weekdays": WEEKDAYS,
        "weeks": weeks,
        "days": [days[d] for d in marked],
        "open": chosen,
        "previous": shift(shown, -1) if shown > shift(this, -BACK) else None,
        "following": shift(shown, 1) if shown < shift(this, AHEAD) else None,
        "this_month": None if shown == this else this,
        "next": later[0] if later and not marked else None,
        "total": sum(entry["count"] for entry in days.values()),
        "pending": sorted(pending, key=lambda row: (row["day"], list(LABELS).index(row["kind"]))),
    }
