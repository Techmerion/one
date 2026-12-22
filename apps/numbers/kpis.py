"""The client's numbers as the first page shows them: the latest month and the year so far, each as income, expenses
and result, and nothing beside them. Only the months the office entered or its own systems sent count: a
year with a month missing names it rather than show a smaller total as if it were the whole, and figures stay
"provisional" until the office closes every month in them. Every month, of any year, is on the numbers page.
A client the office set to quarters sees quarters the same way. A period whose income is not
confirmed yet shows its expenses and VAT, never its income or result, and is named apart from the year's totals
rather than counted in them."""

import calendar
from datetime import date

MONTHS = [
    "Ιανουάριος",
    "Φεβρουάριος",
    "Μάρτιος",
    "Απρίλιος",
    "Μάιος",
    "Ιούνιος",
    "Ιούλιος",
    "Αύγουστος",
    "Σεπτέμβριος",
    "Οκτώβριος",
    "Νοέμβριος",
    "Δεκέμβριος",
]
SHORT = ["Ιαν", "Φεβ", "Μαρ", "Απρ", "Μάι", "Ιουν", "Ιουλ", "Αύγ", "Σεπ", "Οκτ", "Νοέ", "Δεκ"]
QUARTERS = ["Α΄", "Β΄", "Γ΄", "Δ΄"]


def key(year, month):
    return f"{year}-{month:02d}"


def quarter_key(year, quarter):
    return f"{year}-Q{quarter}"


def is_quarter(period_key):
    return period_key[5:6] == "Q"


def parts(period_key):
    """(year, month) of a month, (year, quarter) of a quarter."""
    return int(period_key[:4]), int(period_key[6:] if is_quarter(period_key) else period_key[5:7])


def shift(month_key, months):
    year, month = parts(month_key)
    index = year * 12 + month - 1 + months
    return key(index // 12, index % 12 + 1)


def first_day(period_key):
    year, number = parts(period_key)
    return date(year, (number - 1) * 3 + 1 if is_quarter(period_key) else number, 1)


def last_day(period_key):
    year, number = parts(period_key)
    month = number * 3 if is_quarter(period_key) else number
    return date(year, month, calendar.monthrange(year, month)[1])


def name(period_key):
    """«Σεπτέμβριος 2026» or «Γ΄ τρίμηνο 2026»."""
    year, number = parts(period_key)
    return (
        f"{QUARTERS[number - 1]} τρίμηνο {year}" if is_quarter(period_key) else f"{MONTHS[number - 1]} {year}"
    )


def result(row):
    """Income less expenses; none while the income is not confirmed."""
    return None if row.income is None else row.income - row.expenses


def vat_shown(value):
    """A period's VAT as the client reads it: the amount, and «Χρεωστικό» to pay or «Πιστωτικό» a credit."""
    if value is None:
        return None
    return {
        "amount": abs(value),
        "status": "Χρεωστικό" if value > 0 else "Πιστωτικό" if value < 0 else "Μηδενικό",
    }


def complete(row):
    """A month or quarter the figures cover to its last day."""
    return row.as_of >= last_day(row.month)


def month_range(first, last):
    """«Ιαν – Σεπ 2026», «Οκτ 2025 – Ιαν 2026» or «Σεπ 2026»; «Α΄ – Γ΄ τρίμηνο 2026» or «Α΄ τρίμηνο 2026»."""
    (y1, m1), (y2, m2) = parts(first), parts(last)
    if is_quarter(first):
        return name(first) if first == last else f"{QUARTERS[m1 - 1]} – {QUARTERS[m2 - 1]} τρίμηνο {y2}"
    if first == last:
        return f"{SHORT[m1 - 1]} {y1}"
    return (
        f"{SHORT[m1 - 1]} – {SHORT[m2 - 1]} {y2}"
        if y1 == y2
        else f"{SHORT[m1 - 1]} {y1} – {SHORT[m2 - 1]} {y2}"
    )


def total(rows, keys, title, period):
    """Income, expenses and result over `keys`, with the periods missing, those whose income is not confirmed yet
    (left out of the sums, so that income and expenses always cover the same periods), the earlier periods covered
    only in part (the last one's cover is the period itself), and whether all are final."""
    present = [rows[k] for k in keys if k in rows]
    if not present:
        return None
    counted = [row for row in present if row.income is not None]
    income = sum(row.income for row in counted) if counted else None
    expenses = sum(row.expenses for row in counted) if counted else None
    return {
        "title": title,
        "period": period,
        "income": income,
        "expenses": expenses,
        "result": None if income is None else income - expenses,
        "missing": [name(k) for k in keys if k not in rows],
        "review": [name(row.month) for row in present if row.income is None],
        "partial": [
            f"{name(row.month)} (έως {row.as_of:%d/%m})" for row in present[:-1] if not complete(row)
        ],
        "final": all(row.final for row in present),
    }


def kpis(items, quarterly=False):
    """The latest month (or quarter) and the year so far, from one client's rows; None when there are none."""
    rows = {row.month: row for row in items if is_quarter(row.month) == quarterly}
    if not rows:
        return None
    latest = max(rows)
    year, number = parts(latest)
    row = rows[latest]
    start = first_day(latest)
    current = {
        "title": name(latest),
        "income": row.income,
        "expenses": row.expenses,
        "result": result(row),
        "vat": vat_shown(row.vat),
        "final": row.final,
        "period": ("Όλο το τρίμηνο" if quarterly else "Όλος ο μήνας")
        if complete(row)
        else f"{start.day}/{start.month} – {row.as_of:%d/%m/%Y}"
        if quarterly
        else f"1 – {row.as_of:%d/%m/%Y}",
    }
    year_keys = [(quarter_key if quarterly else key)(year, n) for n in range(1, number + 1)]
    so_far = total(
        rows,
        year_keys,
        f"Από την αρχή του {year}",
        f"1/1 – {row.as_of:%d/%m/%Y}" if not complete(row) else month_range(year_keys[0], latest),
    )
    return {
        "current": current,
        "so_far": so_far,
        "as_of": row.as_of,
        "quarterly": quarterly,
        "mydata": any(rows[k].source == "mydata" for k in year_keys if k in rows),  # the figures shown
        "years": sorted({parts(k)[0] for k in rows}, reverse=True),
    }


def previous_key(period_key):
    """The month or quarter before this one."""
    if not is_quarter(period_key):
        return shift(period_key, -1)
    year, quarter = parts(period_key)
    index = year * 4 + quarter - 2
    return quarter_key(index // 4, index % 4 + 1)


def year_ago_key(period_key):
    """The same month or quarter a year earlier."""
    year, number = parts(period_key)
    return (quarter_key if is_quarter(period_key) else key)(year - 1, number)


def change(now, before):
    """«+12,3%» from `before` to `now`; nothing where an amount is missing or `before` is zero."""
    if now is None or before is None or not before:
        return ""
    percent = (now - before) / abs(before) * 100
    return f"{percent:+.1f}%".replace(".", ",").replace("-", "−")


# What the first page shows of a period, in the order of the office's quarterly report: (row attribute, name, what it
# is). The two VAT amounts are shown only for a period that has them.
PICTURE = (
    ("income", "Σύνολο εσόδων", "Καθαρή αξία, χωρίς ΦΠΑ"),
    ("income_vat", "ΦΠΑ εσόδων", "Ο ΦΠΑ των εσόδων της ίδιας περιόδου"),
    ("expenses", "Σύνολο εξόδων", "Καθαρή αξία, χωρίς ΦΠΑ"),
    ("expenses_vat", "ΦΠΑ εξόδων", "Πληροφοριακό ποσό, όχι κατ’ ανάγκη εκπιπτόμενο"),
)


def _amount(row, field):
    """A period's amount as the client may read it: income not confirmed yet hides its VAT with it."""
    if row is None or (field == "income_vat" and row.income is None):
        return None
    return getattr(row, field)


def _cell(row, field):
    """An amount of the comparison, or the words in its place."""
    if row is None:
        return {"amount": None, "note": "Δεν υπάρχουν στοιχεία"}
    amount = _amount(row, field)
    if amount is None:
        return {
            "amount": None,
            "note": "Σε έλεγχο" if field.startswith("income") and row.income is None else "—",
        }
    return {"amount": amount, "note": ""}


def _change(row, other, field):
    """The change between two periods' amounts: only between two whole periods (the report's own rule: no change is
    worked out between spans that are not equal)."""
    now, before = _amount(row, field), _amount(other, field)
    if other is None or now is None or before is None:
        return {"percent": "", "note": ""}
    if not (complete(row) and complete(other)):
        return {"percent": "", "note": "Μη συγκρίσιμο"}
    return {"percent": change(now, before), "note": ""}


def picture(items, quarterly=False):
    """The client's first page:
    the latest month or quarter as that report draws it (income and its VAT, expenses and their VAT, the estimated VAT)
    and the same amounts beside the period before and the same period a year earlier. None without figures. Income not
    confirmed yet stays «Σε έλεγχο», as everywhere; nothing missing is shown as zero."""
    rows = {row.month: row for row in items if is_quarter(row.month) == quarterly}
    if not rows:
        return None
    latest = max(rows)
    row = rows[latest]
    whole = complete(row)
    before, year_ago = rows.get(previous_key(latest)), rows.get(year_ago_key(latest))
    fields = [
        (field, label, sub)
        for field, label, sub in PICTURE
        if not field.endswith("_vat") or getattr(row, field) is not None
    ]
    word = "τρίμηνο" if quarterly else "μήνας"
    compare = None
    if before or year_ago:
        compare = {
            "columns": [
                {"title": name(latest), "sub": f"Τρέχον {word}" if quarterly else f"Τρέχων {word}"},
                {
                    "title": name(previous_key(latest)),
                    "sub": f"Προηγούμενο {word}" if quarterly else f"Προηγούμενος {word}",
                },
                {
                    "title": name(year_ago_key(latest)),
                    "sub": f"Ίδιο {word} πέρυσι" if quarterly else f"Ίδιος {word} πέρυσι",
                },
            ],
            "lines": [
                {
                    "label": label,
                    "now": _cell(row, field),
                    "before": _cell(before, field),
                    "before_change": _change(row, before, field),
                    "year_ago": _cell(year_ago, field),
                    "year_ago_change": _change(row, year_ago, field),
                }
                for field, label, _sub in fields
            ],
        }
    return {
        "title": name(latest),
        "covers": f"{first_day(latest):%d/%m/%Y} έως {row.as_of:%d/%m/%Y}",
        "whole": whole,
        "final": row.final,
        # Each amount as a card of its own, the way the report draws them, with the same amount of the period before
        # and of a year earlier under it.
        "lines": [
            {
                "label": label,
                "sub": sub,
                **_cell(row, field),
                "beside": [
                    {"title": name(key_), **_cell(other, field), "change": _change(row, other, field)}
                    for key_, other in ((previous_key(latest), before), (year_ago_key(latest), year_ago))
                ]
                if compare
                else [],
            }
            for field, label, sub in fields
        ],
        "vat": vat_shown(row.vat),
        "compare": compare,
        "as_of": row.as_of,
        "quarterly": quarterly,
        "mydata": row.source == "mydata",
    }


def recent_months(today, count=15):
    """The months the office's form offers, this one first: (key, «Σεπτέμβριος 2026»)."""
    first = key(today.year, today.month)
    return [(shift(first, -n), name(shift(first, -n))) for n in range(count)]


def recent_quarters(today, count=8):
    """The quarters the office's form offers, this one first: (key, «Γ΄ τρίμηνο 2026»)."""
    index = today.year * 4 + (today.month - 1) // 3
    return [
        (
            quarter_key((index - n) // 4, (index - n) % 4 + 1),
            name(quarter_key((index - n) // 4, (index - n) % 4 + 1)),
        )
        for n in range(count)
    ]


def year_table(items, year, today, quarterly=False):
    """A χρήση month by month (or quarter by quarter), as the numbers page shows it: each period's figures or a gap,
    the current year up to this period (shown once it has figures), and the total of the periods there are. Only whole
    periods count as missing."""
    rows = {
        row.month: row
        for row in items
        if row.month.startswith(f"{year}-") and is_quarter(row.month) == quarterly
    }
    make, count = (quarter_key, 4) if quarterly else (key, 12)
    current = year == today.year
    last = ((today.month - 1) // 3 + 1 if quarterly else today.month) if current else count
    periods = []
    for number in range(1, last + 1):
        row = rows.get(make(year, number))
        if current and number == last and not row:
            continue
        periods.append(
            {
                "name": f"{QUARTERS[number - 1]} τρίμηνο" if quarterly else MONTHS[number - 1],
                "row": row,
                "result": result(row) if row else None,
                "vat": vat_shown(row.vat) if row else None,
                "partial": bool(row) and not complete(row),
            }
        )
    keys = [make(year, n) for n in range(1, last + 1) if make(year, n) in rows]
    whole = [make(year, n) for n in range(1, last if current else count + 1)]
    # When and from where this year's periods came, said under its table.
    return {
        "year": year,
        "months": periods,
        "total": total(rows, keys, f"Χρήση {year}", "") if keys else None,
        "missing": sum(1 for k in whole if k not in rows),
        "quarterly": quarterly,
        "review": sum(1 for row in rows.values() if row.income is None),
        "vat": any(row.vat is not None for row in rows.values()),
        "as_of": rows[max(rows)].as_of if rows else None,
        "mydata": any(row.source == "mydata" for row in rows.values()),
    }
