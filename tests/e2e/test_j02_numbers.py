"""Journey 2: the office enters month figures on the client's «Νούμερα» page; the client sees the latest month first,
beside the month before and the same month a year earlier, «Προσωρινά» until the
office closes the month, and the year month by month, the missing month named, on «Οι αριθμοί σας»."""

from decimal import Decimal

import pytest

from .conftest import SIZES, SUBMIT

# Synthetic months of 2026 (today is in October 2026): May is left out on purpose.
MONTHS = {
    "2026-01": ("10.000,00", "7.500,00"),
    "2026-02": ("11.000,00", "8.000,00"),
    "2026-03": ("12.000,00", "8.500,00"),
    "2026-04": ("9.500,00", "9.900,00"),
    "2026-06": ("14.250,50", "10.100,25"),
    "2026-07": ("15.000,00", "11.000,00"),
    "2026-08": ("8.000,00", "6.000,00"),
    "2026-09": ("13.400,00", "9.250,40"),
}


def euro(value: Decimal) -> str:
    text = f"{abs(value):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return ("−" if value < 0 else "") + text


def amount(text):
    return Decimal(text.replace(".", "").replace(",", "."))


def figures_form(desk, client):
    desk.goto(f"/b/{client.id}/office/numbers/")
    form = desk.page.locator(f"#figures form[action='/b/{client.id}/office/figures/']:has([name=income])")
    if not form.is_visible():
        desk.page.locator("#figures details > summary").first.click()
    return form


@pytest.mark.parametrize("size", SIZES)
def test_month_figures_and_year_so_far(size, office, make_client):
    client = make_client(size)
    desk, owner = office.admin, client.owner
    owner.goto(client.path)
    assert "θα εμφανίζονται εδώ μόλις τα περάσει το γραφείο" in owner.body()

    for month, (income, expenses) in MONTHS.items():
        form = figures_form(desk, client)
        form.locator("[name=month]").select_option(month)
        form.locator("[name=income]").fill(income)
        form.locator("[name=expenses]").fill(expenses)
        status, body = desk.submit(form.locator(SUBMIT), "/office/figures/")
        assert status == 201 and body["month"] == month and body["final"] is False, body
    desk.goto(f"/b/{client.id}/office/numbers/", shot=f"j02-01-{size}-office-figures-entered")

    owner.goto(client.path, shot=f"j02-02-{size}-client-first-page-numbers")
    picture = owner.page.locator("section.picture")
    owner.page.wait_for_timeout(1500)  # the amounts count up to their value
    current = picture.inner_text()
    income, expenses = (amount(x) for x in MONTHS["2026-09"])
    assert "Σεπτέμβριος 2026" in current and "Προσωρινά" in current, current
    assert euro(income) in current and euro(expenses) in current, current
    # Under each amount the month before, with the change between two whole months, and the same month a year
    # earlier.
    before_in, before_out = (amount(x) for x in MONTHS["2026-08"])
    compare = "\n".join(picture.locator("dl.metric-beside").all_inner_texts())
    assert "Αύγουστος 2026" in compare and euro(before_in) in compare and euro(before_out) in compare, compare
    assert "+67,5%" in compare and "Σεπτέμβριος 2025" in compare and "Δεν υπάρχουν στοιχεία" in compare, (
        compare
    )
    assert "myDATA" not in current, "figures the office typed are not labelled as myDATA's"
    assert owner.page.locator("#calendar table.cal-grid").count() == 1, "the calendar, beside the numbers"
    assert owner.page.locator("#pending").count() == 1, "and under the two, what is needed from the client"
    owner.goto(f"{client.path}numbers/", shot=f"j02-03-{size}-client-numbers-page")
    year = owner.page.locator("section.months").inner_text()
    total_in = sum(amount(i) for i, _ in MONTHS.values())
    total_out = sum(amount(e) for _, e in MONTHS.values())
    assert euro(total_in) in year and euro(total_out) in year and euro(total_in - total_out) in year, year
    assert "Μάιος" in year and "Χωρίς στοιχεία" in year, (
        "the missing month is named, not hidden in a smaller total"
    )

    # The office closes September (as the «Οριστικοποίηση» button's request would; the button itself is the next
    # test): the client reads «Οριστικά» for it; the year stays provisional.
    # With the mark of the figures its page shows.
    desk.goto(f"/b/{client.id}/office/numbers/")
    mark = desk.page.locator("#figures form:has(input[name=month][value='2026-09']) input[name=seen]")
    body = desk.post(
        f"/b/{client.id}/office/figures/",
        {"action": "finalize", "month": "2026-09", "seen": mark.get_attribute("value")},
    )
    assert body["final"] is True, body
    owner.goto(client.path, shot=f"j02-04-{size}-client-month-final")
    current = owner.page.locator("section.picture .picture-period").inner_text()
    assert "Οριστικά" in current and "Προσωρινά" not in current, current


def test_office_closes_month_with_its_button(office, make_client):
    """Found by this journey: a form with a field named "action" posted to «[object HTMLInputElement]»."""
    client = make_client("desktop")
    desk = office.admin
    desk.post(
        f"/b/{client.id}/office/figures/", {"month": "2026-09", "income": "1.000,00", "expenses": "500,00"}
    )
    desk.goto(f"/b/{client.id}/office/numbers/")
    close = desk.page.locator(
        "#figures form:has(input[name=action][value=finalize]):has(input[value='2026-09'])"
    )
    if not close.is_visible():
        desk.page.locator("#figures details > summary").first.click()
    response = desk.press(close.locator(SUBMIT))
    assert response.url.endswith(f"/b/{client.id}/office/figures/"), response.url
    assert response.status == 201
