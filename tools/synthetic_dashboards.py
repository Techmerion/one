"""Synthetic dashboards for the Numbers page, in the office's style.

Three kinds, all for one business and month: the monthly picture (revenue, costs, result, twelve months), VAT
(output, input, payable, the deadline) and payroll (people, gross pay, employer contributions, cost per person).
Plain HTML with inline SVG charts: no scripts, images or CSS-generated text, so the scripted and AI checks read
every word and no rendered review is needed. The numbers are generated from the AFM and period (repeatable) and
the page says SYNTHETIC on top.

    python tools/synthetic_dashboards.py <afm> <YYYY-MM> <out_dir> ["Business name"]
"""

import hashlib
import random
import sys
from datetime import date
from html import escape
from pathlib import Path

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
MONTHS_GEN = [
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

STYLE = """
:root{--ink:#153247;--muted:#537181;--teal:#168577;--teal-soft:#d9efeb;--amber:#b7791f;--line:#dbe4e8;--bg:#f4f6f7;--card:#fff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:980px;margin:0 auto;padding:24px 16px 48px;display:grid;gap:18px}
header,section{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:22px}
.tag{font-size:12px;letter-spacing:.08em;color:var(--amber);font-weight:700}
h1{font-size:28px;line-height:1.2;margin:6px 0}h2{font-size:19px;margin:0 0 12px}p{margin:6px 0}
.muted{color:var(--muted)}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px}
.kpi{border-left:4px solid var(--teal);padding:8px 14px;background:#fafcfc;border-radius:0 10px 10px 0}
.kpi b{display:block;font-size:26px;font-variant-numeric:tabular-nums}.kpi small{color:var(--muted)}
.up{color:var(--teal)}.down{color:#b23b3b}svg{width:100%;height:auto;display:block}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}td,th{padding:8px 6px;border-bottom:1px solid var(--line);text-align:left}
td.n,th.n{text-align:right;white-space:nowrap}.note{background:var(--teal-soft);border-radius:10px;padding:12px 14px}
"""


def money(value, decimals=0):
    text = f"{value:,.{decimals}f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return text + " €"


def dec(value):
    return f"{value:.1f}".replace(".", ",")


def pct(value):
    return (f"{value:+.1f}%").replace(".", ",")


def _rng(afm, period, kind):
    return random.Random(int(hashlib.sha256(f"{afm}|{period}|{kind}".encode()).hexdigest()[:12], 16))


def _months(period):
    year, month = map(int, period.split("-"))
    out = []
    for back in range(11, -1, -1):
        m = month - back
        y = year + (m - 1) // 12
        m = (m - 1) % 12 + 1
        out.append((y, m))
    return out


def bars(values, labels, highlight_last=True, second=None):
    """An SVG bar chart (second: an optional series drawn as a line)."""
    width, height, left, bottom = 640, 220, 8, 28
    top = max(values + (second or [])) * 1.12 or 1
    step = (width - left * 2) / len(values)
    parts = [f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="Διάγραμμα">']
    for i in range(4):
        y = 10 + (height - bottom - 10) * i / 3
        parts.append(f'<line x1="0" x2="{width}" y1="{y:.1f}" y2="{y:.1f}" stroke="#dbe4e8"/>')
    for i, (value, label) in enumerate(zip(values, labels)):
        h = (height - bottom - 10) * value / top
        x = left + i * step + step * 0.18
        color = "#168577" if (i == len(values) - 1 and highlight_last) else "#9fcfc6"
        parts.append(
            f'<rect x="{x:.1f}" y="{height - bottom - h:.1f}" width="{step * 0.64:.1f}" height="{h:.1f}" rx="3" fill="{color}"/>'
        )
        parts.append(
            f'<text x="{x + step * 0.32:.1f}" y="{height - 8}" font-size="12" text-anchor="middle" fill="#537181">{label}</text>'
        )
    if second:
        points = " ".join(
            f"{left + i * step + step * 0.5:.1f},{height - bottom - (height - bottom - 10) * v / top:.1f}"
            for i, v in enumerate(second)
        )
        parts.append(f'<polyline points="{points}" fill="none" stroke="#b7791f" stroke-width="2.5"/>')
    parts.append("</svg>")
    return "".join(parts)


def page(title, eyebrow, afm, period, name, body):
    year, month = map(int, period.split("-"))
    return f"""<!doctype html><html lang="el"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(title)}</title><style>{STYLE}</style></head><body><main>
<header><div class="tag">ΣΥΝΘΕΤΙΚΟ ΠΑΡΑΔΕΙΓΜΑ · ΟΧΙ ΠΡΑΓΜΑΤΙΚΑ ΔΕΔΟΜΕΝΑ</div><p class="muted">{escape(eyebrow)}</p>
<h1>{escape(title)}</h1><p>{escape(name)} · ΑΦΜ: {afm} · Περίοδος {period} ({MONTHS[month - 1]} {year})</p></header>
{body}
<p class="muted">Ετοιμάστηκε από το γραφείο Τεκμήριον. Ποσά σε ευρώ· όπου δεν γράφεται αλλιώς, χωρίς ΦΠΑ.</p>
</main></body></html>"""


def split_total(total, weights):
    """Whole-unit parts of a total, the last taking the remainder: shown parts always add up (the AI check sums
    them)."""
    parts = [round(total * w / sum(weights)) for w in weights[:-1]]
    return parts + [total - sum(parts)]


def monthly(afm, period, name):
    rng = _rng(afm, period, "monthly")
    months = _months(period)
    base = rng.uniform(28000, 60000)
    # Whole euros from the start, so every difference and total shown is exact.
    revenue = [
        round(base * (1 + 0.18 * __import__("math").sin((m - 3) / 12 * 6.283)) * rng.uniform(0.92, 1.08))
        for _, m in months
    ]
    costs = [round(r * rng.uniform(0.68, 0.84)) for r in revenue]
    r, c = revenue[-1], costs[-1]
    result = r - c
    change = (r / revenue[-2] - 1) * 100
    split = [
        ("Αγορές εμπορευμάτων", 0.52),
        ("Μισθοδοσία και εισφορές", 0.27),
        ("Ενοίκιο και κοινόχρηστα", 0.09),
        ("Ενέργεια", 0.06),
        ("Λοιπά έξοδα", 0.06),
    ]
    rows = "".join(
        f'<tr><td>{label}</td><td class="n">{money(part)}</td><td class="n">{share * 100:.0f}%</td></tr>'
        for (label, share), part in zip(split, split_total(c, [share for _, share in split]))
    )
    margin = result / r * 100
    body = f"""<section><h2>Οι βασικοί αριθμοί του μήνα</h2><div class="grid">
<div class="kpi"><small>Έσοδα</small><b>{money(r)}</b><small class="{"up" if change >= 0 else "down"}">{pct(change)} από τον προηγούμενο μήνα</small></div>
<div class="kpi"><small>Έξοδα</small><b>{money(c)}</b><small>{c / r * 100:.0f}% των εσόδων</small></div>
<div class="kpi"><small>Αποτέλεσμα πριν από φόρους</small><b>{money(result)}</b><small>περιθώριο {dec(margin)}%</small></div>
<div class="kpi"><small>Έσοδα 12 μηνών</small><b>{money(sum(revenue))}</b><small>κυλιόμενο σύνολο</small></div></div></section>
<section><h2>Έσοδα (στήλες) και έξοδα (γραμμή), 12 μήνες</h2>{bars(revenue, [SHORT[m - 1] for _, m in months], second=costs)}</section>
<section><h2>Πού πήγαν τα έξοδα</h2><table><thead><tr><th>Κατηγορία</th><th class="n">Ποσό</th><th class="n">Μερίδιο</th></tr></thead><tbody>{rows}</tbody></table></section>
<section class="note"><h2>Τι σημαίνει</h2><p>{"Τα έσοδα ανέβηκαν" if change >= 0 else "Τα έσοδα έπεσαν"} {pct(abs(change)).lstrip("+")} σε σχέση με τον προηγούμενο μήνα. Το περιθώριο {dec(margin)}% {"είναι πάνω" if margin > 20 else "είναι κάτω"} από το 20% που θέσαμε ως στόχο για τον κλάδο σας. Αν θέλετε να δούμε μαζί τις αγορές εμπορευμάτων, απαντήστε στα μηνύματα.</p></section>"""
    return page(
        f"Μηνιαία εικόνα {MONTHS_GEN[int(period[5:]) - 1]}", "ΟΙ ΑΡΙΘΜΟΙ ΣΑΣ", afm, period, name, body
    )


def vat(afm, period, name):
    rng = _rng(afm, period, "vat")
    months = _months(period)
    sales = [rng.uniform(30000, 55000) for _ in months]
    # Whole cents, kept as integers so every difference shown is exact.
    output = [round(s * 24 * rng.uniform(0.55, 0.75)) for s in sales]  # mixed 24%/13% sales
    inputs = [round(o * rng.uniform(0.55, 0.85)) for o in output]
    payable = output[-1] - inputs[-1]

    def euros(cents):
        return money(cents / 100, 2)

    year, month = map(int, period.split("-"))
    due_month = month % 12 + 1
    due = date(
        year + (month == 12), due_month, 28 if due_month == 2 else 30 if due_month in (4, 6, 9, 11) else 31
    )
    rows = "".join(
        f'<tr><td>{SHORT[m - 1]} {y}</td><td class="n">{euros(o)}</td><td class="n">{euros(i)}</td><td class="n">{euros(o - i)}</td></tr>'
        for (y, m), o, i in list(zip(months, output, inputs))[-6:]
    )
    body = f"""<section><h2>ΦΠΑ {MONTHS_GEN[month - 1]}</h2><div class="grid">
<div class="kpi"><small>ΦΠΑ πωλήσεων</small><b>{euros(output[-1])}</b></div>
<div class="kpi"><small>ΦΠΑ αγορών και εξόδων</small><b>{euros(inputs[-1])}</b></div>
<div class="kpi"><small>Προς απόδοση</small><b>{euros(payable)}</b><small>έως {due.strftime("%d/%m/%Y")}</small></div></div></section>
<section><h2>ΦΠΑ προς απόδοση, 12 μήνες</h2>{bars([(o - i) / 100 for o, i in zip(output, inputs)], [SHORT[m - 1] for _, m in months])}</section>
<section><h2>Οι τελευταίοι έξι μήνες</h2><table><thead><tr><th>Μήνας</th><th class="n">Πωλήσεων</th><th class="n">Αγορών</th><th class="n">Απόδοση</th></tr></thead><tbody>{rows}</tbody></table></section>
<section class="note"><h2>Τι χρειάζεται από εσάς</h2><p>Η δήλωση υποβάλλεται από το γραφείο έως {due.strftime("%d/%m/%Y")}. Η πληρωμή γίνεται από εσάς με την ταυτότητα οφειλής που θα δείτε στα έγγραφα. Αν λείπουν τιμολόγια αγορών, ανεβάστε τα πριν από τις 20 του μήνα.</p></section>"""
    return page(f"ΦΠΑ {MONTHS_GEN[month - 1]}", "ΦΟΡΟΛΟΓΙΚΑ", afm, period, name, body)


def payroll(afm, period, name):
    rng = _rng(afm, period, "payroll")
    months = _months(period)
    people = rng.randint(3, 9)
    gross = [
        people * rng.uniform(1050, 1450) * (1.5 if m in (12,) else 1.25 if m in (4, 7) else 1.0)
        for _, m in months
    ]
    employer = [g * 0.2179 for g in gross]  # employer contributions, 2026 rate used for the example
    g, e = round(gross[-1]), employer[-1]
    shares = split_total(g, [rng.uniform(0.8, 1.2) for _ in range(people)])
    rows = "".join(
        f'<tr><td>Εργαζόμενος {i + 1}</td><td>{"Πλήρης" if i % 3 else "Μερική"}</td><td class="n">{money(s)}</td></tr>'
        for i, s in enumerate(shares)
    )
    body = f"""<section><h2>Μισθοδοσία {MONTHS_GEN[int(period[5:]) - 1]}</h2><div class="grid">
<div class="kpi"><small>Εργαζόμενοι</small><b>{people}</b></div>
<div class="kpi"><small>Μικτές αποδοχές</small><b>{money(g)}</b></div>
<div class="kpi"><small>Εισφορές εργοδότη</small><b>{money(e)}</b></div>
<div class="kpi"><small>Κόστος ανά εργαζόμενο</small><b>{money((g + e) / people)}</b></div></div></section>
<section><h2>Συνολικό κόστος μισθοδοσίας, 12 μήνες</h2>{bars([a + b for a, b in zip(gross, employer)], [SHORT[m - 1] for _, m in months])}<p class="muted">Οι ψηλότερες στήλες είναι τα δώρα Πάσχα, το επίδομα αδείας και το δώρο Χριστουγέννων.</p></section>
<section><h2>Ανά εργαζόμενο (μικτά, χωρίς ονόματα)</h2><table><thead><tr><th>Θέση</th><th>Απασχόληση</th><th class="n">Μικτά</th></tr></thead><tbody>{rows}</tbody></table></section>
<section class="note"><h2>Τι χρειάζεται από εσάς</h2><p>Στείλτε υπερωρίες και άδειες του μήνα έως τις 25. Οι εισφορές πληρώνονται έως το τέλος του επόμενου μήνα· θα δείτε την ενέργεια στο «Σήμερα».</p></section>"""
    return page(f"Μισθοδοσία {MONTHS_GEN[int(period[5:]) - 1]}", "ΠΡΟΣΩΠΙΚΟ", afm, period, name, body)


KINDS = {"monthly": monthly, "vat": vat, "payroll": payroll}
TITLES = {"monthly": "Μηνιαία εικόνα", "vat": "ΦΠΑ", "payroll": "Μισθοδοσία"}


def build_all(afm, period, name="SYNTHETIC επιχείρηση"):
    """{kind: (filename, html bytes)}; the file name carries the AFM and period, as the checks expect."""
    return {
        kind: (f"{kind}_dashboard_{afm}_{period}.html", fn(afm, period, name).encode())
        for kind, fn in KINDS.items()
    }


if __name__ == "__main__":
    afm, period, out = sys.argv[1], sys.argv[2], Path(sys.argv[3])
    out.mkdir(parents=True, exist_ok=True)
    for filename, html in build_all(afm, period, *(sys.argv[4:5] or [])).values():
        (out / filename).write_bytes(html)
        print("wrote", out / filename)
