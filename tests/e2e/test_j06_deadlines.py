"""Journey 6: the office adds a payment with an RF code for one client and a deadline for several at once
(«Αποστολή σε πελάτες»); the client finds each on its day in the first page's calendar, copies the
code, and marks the payment paid; reminders fall 14, 7 and
2 days before at 09:00 Greek time (the working day before when that day is not one), and nothing reaches the client
after the deadline, while the office is told it lapsed."""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from .conftest import SIZES
from .flows import SUBMIT

ATHENS = ZoneInfo("Europe/Athens")
PAYMENT_NOTICE = "Έχετε μια νέα πληρωμή στον χώρο σας. Το ποσό και ο κωδικός πληρωμής είναι εκεί."
DEADLINE_NOTICE = "Έχετε μια εκκρεμότητα στον χώρο σας. Δείτε τι χρειάζεται."
LAPSED = "Μια προθεσμία πελάτη έληξε χωρίς να γίνει. Δείτε ποια και επικοινωνήστε με τον πελάτη."


def rf(reference):
    """An RF creditor reference (ISO 11649) with its check digits."""
    digits = "".join(str(int(c, 36)) for c in reference + "RF00")
    return f"RF{98 - int(digits) % 97:02d}{reference}"


def stages(due: datetime, days=(14, 7, 2)):
    """The moments the product rule names, computed here on their own: 09:00 Athens, n days before, moved to the
    working day before when that day is a weekend or a Greek public holiday, never later than an hour before."""
    due = due.astimezone(ATHENS)
    from apps.obligations.greek_holidays import public_holidays

    off = public_holidays([due.year - 1, due.year])
    out = []
    for n in days:
        day = due.date() - timedelta(days=n)
        while day.weekday() >= 5 or day in off:
            day -= timedelta(days=1)
        out.append(min(datetime.combine(day, time(9), ATHENS), due - timedelta(hours=1)))
    return sorted(set(out))


def day_panel(owner, client, day):
    """The first page with its calendar open on a day: what stands on that day, as the client reads it."""
    owner.goto(f"{client.path}?day={day.isoformat()}")
    panel = owner.page.locator(f"[data-day-panel='{day.isoformat()}']")
    panel.wait_for(state="visible")
    return panel


def add_payment(desk, client, due_day, code, amount="1.248,60"):
    desk.goto(f"/b/{client.id}/office/dates/")
    form = desk.page.locator(f"form[action='/b/{client.id}/office/obligations/create/']:has([name=code])")
    if not form.is_visible():
        desk.page.locator("details:has([name=code]) > summary").first.click()
    form.locator("[name=category]").select_option("vat")
    form.locator("[name=title]").fill("ΦΠΑ Οκτωβρίου 2026")
    form.locator("[name=amount]").fill(amount)
    form.locator("[name=due_date]").fill(due_day.isoformat())
    form.locator("[name=code]").fill(code)
    status, body = desk.submit(form.locator(SUBMIT), "/office/obligations/create/")
    assert status == 201 and body["message"] == "Η πληρωμή προστέθηκε και ο πελάτης ειδοποιήθηκε.", body
    return body["id"]


@pytest.mark.parametrize("size", SIZES)
def test_payment_and_deadline_for_many_reach_the_client(size, office, make_client, stack):
    client = make_client(size)
    other = make_client("desktop")
    desk, owner = office.admin, client.owner
    due_day = date.today() + timedelta(days=20)
    code = rf("53900754" + client.afm[-4:])
    payment = add_payment(desk, client, due_day, code)

    # One deadline to both clients from «Αποστολή σε πελάτες».
    desk.goto("/office/send/", shot=f"j06-01-{size}-office-send-to-clients")
    form = desk.page.locator("form.compose")
    form.locator("[name=title]").fill("Τιμολόγια αγορών Οκτωβρίου")
    form.locator("[name=action_text]").fill("Ανεβάστε τα τιμολόγια αγορών του Οκτωβρίου στον φάκελό σας.")
    form.locator("[name=due_date]").fill((date.today() + timedelta(days=10)).isoformat())
    for c in (client, other):
        form.locator(f"input[name=clients][value='{c.id}']").check()
    status, body = desk.submit(form.locator(SUBMIT), "/office/send/")
    assert status in (200, 201), body
    desk.page.wait_for_load_state("networkidle")
    desk.shoot(f"j06-02-{size}-office-sent-to-clients")
    for c in (client, other):
        count = stack.psql(
            f"SELECT count(*) FROM obligations_obligation WHERE business_id = '{c.id}' "
            "AND title = 'Τιμολόγια αγορών Οκτωβρίου'"
        )
        assert count == "1", f"{c.name}: {count} copies of the deadline"
    stack.wait_jobs()

    deadline = day_panel(owner, client, date.today() + timedelta(days=10)).inner_text()
    assert "Τιμολόγια αγορών Οκτωβρίου" in deadline and "ΦΠΑ Οκτωβρίου 2026" not in deadline, deadline
    payments = day_panel(owner, client, due_day)
    payments.locator("a[data-open-day='all']").press("Enter")
    assert owner.page.locator("#pending-title:focus").count() == 1
    owner.page.locator(f"a[data-day='{due_day.isoformat()}']").press("Enter")
    assert payments.locator(".cal-date:focus").count() == 1
    owner.shoot(f"j06-03-{size}-client-today-payment")
    text = payments.inner_text()
    assert "1.248,60" in text and "ΦΠΑ Οκτωβρίου 2026" in text, text
    payments.get_by_role("button", name="Αντιγραφή κωδικού").click()
    assert owner.page.evaluate("navigator.clipboard.readText()") == code, (
        "Copy puts the exact code on the clipboard"
    )
    assert "Ο κωδικός αντιγράφηκε" in owner.feedback()
    owner.goto(f"{client.path}notifications/", shot=f"j06-04-{size}-client-notified")
    assert PAYMENT_NOTICE in owner.body() and DEADLINE_NOTICE in owner.body()
    owner.goto(f"{client.path}obligations/{payment}/", shot=f"j06-05-{size}-client-payment-page")

    # «Πλήρωσα», as its button's request is sent (the button itself: test_paid_button_on_first_page).
    revision = stack.psql(f"SELECT revision FROM obligations_obligation WHERE id = '{payment}'")
    owner.post(f"{client.path}obligations/{payment}/action/", {"action": "submit", "revision": revision})
    assert stack.psql(f"SELECT status FROM obligations_obligation WHERE id = '{payment}'") == "received"
    paid = day_panel(
        owner, client, due_day
    )  # still on its day, now the office's move: nothing left to copy or press
    owner.shoot(f"j06-06-{size}-client-today-after-paid")
    assert "ΦΠΑ Οκτωβρίου 2026" in paid.inner_text() and "Περιμένει το γραφείο" in paid.inner_text()
    assert (
        paid.get_by_role("button", name="Πλήρωσα").count() == 0 and paid.locator(".pay-fields").count() == 0
    )
    desk.goto(f"/b/{client.id}/office/dates/", shot=f"j06-07-{size}-office-client-payment-received")


def test_paid_button_on_first_page(office, make_client, stack):
    client = make_client("phone")
    due = date.today() + timedelta(days=20)
    payment = add_payment(office.admin, client, due, rf("1234567"))
    # The month, then the day pressed in the calendar: its panel opens in place and the address keeps the day.
    client.owner.goto(f"{client.path}?month={due:%Y-%m}")
    client.owner.page.locator(f"a[data-day='{due.isoformat()}']").click()
    panel = client.owner.page.locator(f"[data-day-panel='{due.isoformat()}']")
    panel.wait_for(state="visible")
    assert f"day={due.isoformat()}" in client.owner.page.url, client.owner.page.url

    # The link just used disappears in each direction. Tab must stay in the newly revealed content.
    page = client.owner.page
    panel.locator("a[data-open-day='all']").press("Enter")
    pending = page.locator("[data-day-list]")
    pending.wait_for(state="visible")
    entry = pending.locator(f"a[data-open-day='{due.isoformat()}']")
    assert entry.is_visible()
    assert page.locator("#pending-title:focus").count() == 1
    page.keyboard.press("Tab")
    assert page.locator("#pending :focus").count() == 1
    entry.press("Enter")
    panel.wait_for(state="visible")
    assert panel.locator(".cal-date:focus").count() == 1
    page.keyboard.press("Tab")
    assert panel.locator("a[data-open-day='all']:focus").count() == 1

    button = panel.get_by_role("button", name="Πλήρωσα")
    response = client.owner.press(button)
    assert response.url.endswith(f"/obligations/{payment}/action/"), response.url
    assert response.status in (200, 201)


def test_reminders_14_7_2_at_nine_and_none_after_deadline(office, make_client, stack):
    client = make_client("desktop")
    due_day = date.today() + timedelta(days=20)
    payment = add_payment(office.admin, client, due_day, rf("7700" + client.afm[-6:]))

    def row():
        return stack.rows(
            f"SELECT to_char(due_at AT TIME ZONE 'Europe/Athens', 'YYYY-MM-DD HH24:MI'), "
            f"to_char(next_reminder_at AT TIME ZONE 'Europe/Athens', 'YYYY-MM-DD HH24:MI'), "
            f"reminder_days::text FROM obligations_obligation WHERE id = '{payment}'"
        )[0]

    due_text, next_text, days = row()
    assert days == "[14, 7, 2]", f"the office's default reminders: {days}"
    due = datetime.strptime(due_text, "%Y-%m-%d %H:%M").replace(tzinfo=ATHENS)
    assert due_text.endswith("23:59"), "a deadline from the form runs to the end of its day, Greek time"
    now = datetime.now(ATHENS)
    expected = [m for m in stages(due) if m > now + timedelta(hours=12)][0]
    assert next_text == expected.strftime("%Y-%m-%d %H:%M"), (next_text, expected)
    assert next_text.endswith("09:00")

    def reminders():
        return stack.rows(
            f"SELECT event_key, action_text FROM notifications_notification WHERE obligation_id = "
            f"'{payment}' AND event_key ~ ':d[0-9]+$' ORDER BY event_key"
        )

    # The clock moved to each stage in turn (the deadline brought nearer, the reminder due a minute ago). The deadline
    # is the end of the Greek calendar day `left` days on, as the form sets it: the reminder counts calendar days, and
    # "now + 14 days + 2 hours", at 23:58 Greek time, is 15 of them.
    for left in (14, 7, 2):
        stack.psql(
            f"UPDATE obligations_obligation SET due_at = (((now() AT TIME ZONE 'Europe/Athens')::date + {left}) "
            f"+ time '23:59') AT TIME ZONE 'Europe/Athens', "
            f"next_reminder_at = now() - interval '1 minute' WHERE id = '{payment}'"
        )
        stack.sweep(client.id)
        said = [text for key, text in reminders() if key.endswith(f":d{left}")]
        assert (
            said
            and said[0]
            == f"Σε {left} ημέρες λήγει μια πληρωμή σας. Το ποσό και ο κωδικός πληρωμής είναι στον χώρο σας."
        ), said
        due_text, next_text, _ = row()
        due = datetime.strptime(due_text, "%Y-%m-%d %H:%M").replace(tzinfo=ATHENS)
        later = [m for m in stages(due) if m > datetime.now(ATHENS)]
        assert next_text == (later[0].strftime("%Y-%m-%d %H:%M") if later else ""), (left, next_text, later)
    stack.wait_jobs()
    client.owner.goto(f"{client.path}notifications/", shot="j06-08-client-reminders-received")
    assert "Σε 7 ημέρες λήγει μια πληρωμή σας" in client.owner.body()

    # Past the deadline: nothing more to the client; the office is told once.
    before = len(reminders())
    stack.psql(
        f"UPDATE obligations_obligation SET due_at = now() - interval '1 hour', "
        f"next_reminder_at = now() - interval '1 minute' WHERE id = '{payment}'"
    )
    stack.sweep(client.id)
    stack.sweep(client.id)
    assert len(reminders()) == before, "a reminder was made after the deadline"
    assert row()[1] == "", "no reminder is left to come after the deadline"
    lapsed = stack.rows(
        f"SELECT count(*) FROM notifications_notification WHERE obligation_id = '{payment}' "
        f"AND action_text = '{LAPSED}' AND channel = 'inapp'"
    )
    assert lapsed[0][0] == "1", f"the office is told once that it lapsed: {lapsed}"
    stack.wait_jobs()
    office.admin.goto(f"/b/{client.id}/notifications/", shot="j06-09-office-told-deadline-lapsed")
    assert LAPSED in office.admin.body()


def test_acknowledge_button_on_deadline_page(office, make_client, stack):
    client = make_client("desktop")
    payment = add_payment(office.admin, client, date.today() + timedelta(days=20), rf("2468013"))
    client.owner.goto(f"{client.path}obligations/{payment}/")
    response = client.owner.press(client.owner.page.get_by_role("button", name="Έλαβα γνώση"))
    assert response.url.endswith(f"/obligations/{payment}/action/"), response.url
    assert response.status in (200, 201)


def office_acts(desk, client, payment, action, note):
    """One of the office's buttons on the payment's page, with its note, as a person presses it."""
    desk.goto(f"/b/{client.id}/obligations/{payment}/")
    form = desk.page.locator(f"form[action='/b/{client.id}/obligations/{payment}/action/']")
    form.locator("[name=note]").fill(note)
    status, body = desk.submit(form.locator(f"button[value={action}]"), f"/obligations/{payment}/action/")
    assert status == 200, body
    return body


def pressed(device, button):
    """Press one of a payment's buttons and let the page arrive again: its answer always sends the page to the
    payment's own page (obligation_act), and a goto() straight after the press was interrupted by that load."""
    with device.page.expect_navigation(timeout=20_000):
        answer = device.press(button)
    device.page.wait_for_load_state("networkidle")
    return answer


def test_a_proof_request_keeps_paid_and_a_request_to_pay_again_says_why(office, make_client, stack):
    """After «Πλήρωσα» the office asked only for the receipt, and the phone showed the
    payment card and its code to copy again, with a reminder to pay on its way. On a phone and in the office's view,
    with what the database holds and through a reminder round."""
    client = make_client("phone")
    desk, owner = office.admin, client.owner
    due = date.today() + timedelta(days=20)
    payment = add_payment(desk, client, due, rf("2468" + client.afm[-6:]))

    def held():
        return stack.rows(
            f"SELECT status, coalesce(submitted_at::text, '') FROM obligations_obligation WHERE id = '{payment}'"
        )[0]

    def told(event):
        return stack.psql(
            f"SELECT count(*) FROM notifications_notification WHERE obligation_id = '{payment}' "
            f"AND channel = 'inapp' AND event_key LIKE '%:{event}'"
        )

    def reminders():
        return stack.psql(
            f"SELECT count(*) FROM notifications_notification WHERE obligation_id = '{payment}' "
            "AND event_key ~ ':d[0-9]+$'"
        )

    panel = day_panel(owner, client, due)
    assert pressed(owner, panel.get_by_role("button", name="Πλήρωσα")).status in (200, 201)
    status, said = held()
    assert status == "received" and said

    # The office asks for the evidence only: «Πλήρωσα» stands.
    want = "Συνθετικό: στείλτε το αποδεικτικό της τράπεζας."
    assert office_acts(desk, client, payment, "proof", want)["status"] == "proof"
    desk.goto(f"/b/{client.id}/obligations/{payment}/", shot="j06-10-office-asked-for-proof")
    assert "Ζητήθηκε αποδεικτικό από τον πελάτη" in desk.body()
    assert held() == ["proof", said] and told("proof") == "1"
    stack.wait_jobs()

    # The phone: what is asked stands on today, with nothing to pay, copy or press «Πλήρωσα» on.
    asked = day_panel(owner, client, date.today())
    owner.shoot("j06-11-phone-proof-asked")
    words = asked.inner_text()
    assert "δεν χρειάζεται να πληρώσετε ξανά" in words and want in words, words
    assert "1.248,60" not in words and asked.locator(".pay-fields").count() == 0
    assert asked.get_by_role("button", name="Πλήρωσα").count() == 0
    # A reminder round with the payment's reminder due: nothing asks for the money.
    stack.psql(
        f"UPDATE obligations_obligation SET next_reminder_at = now() - interval '1 minute' WHERE id = '{payment}'"
    )
    stack.sweep(client.id)
    assert reminders() == "0", "a reminder to pay was made while only the evidence is asked"
    owner.goto(f"{client.path}obligations/{payment}/", shot="j06-12-phone-proof-page")
    page = owner.body()
    assert "Δεν χρειάζεται να πληρώσετε ξανά" in page and want in page, page
    assert "Πληρώστε το ποσό" not in page  # nor the standard words to pay
    assert owner.page.get_by_role("button", name="Πλήρωσα", exact=True).count() == 0
    assert owner.page.locator(".pay-fields").count() == 0
    answer = pressed(owner, owner.page.get_by_role("button", name="Έστειλα το αποδεικτικό"))
    assert answer.status in (200, 201)
    assert held() == ["received", said]  # the payment keeps the time it was said made
    # After the evidence the page asks for no money. The office keeps them.
    owner.goto(f"{client.path}obligations/{payment}/", shot="j06-13-phone-after-the-evidence")
    page = owner.body()
    assert "Στάλθηκε το αποδεικτικό" in page and "δεν χρειάζεται να πληρώσετε ξανά" in page, page
    assert "Πληρώστε το ποσό" not in page
    assert owner.page.locator(".pay-fields").count() == 0
    assert owner.page.get_by_role("button", name="Πλήρωσα", exact=True).count() == 0
    desk.goto(f"/b/{client.id}/obligations/{payment}/", shot="j06-14-office-keeps-the-payments-details")
    assert desk.page.locator(".pay-fields").count() == 1 and "Στάλθηκε το αποδεικτικό" in desk.body()

    # The other button asks for the payment itself again, and says why.
    why = "Συνθετικό: η πληρωμή δεν πιστώθηκε στον λογαριασμό."
    assert office_acts(desk, client, payment, "reopen", why)["status"] == "open"
    assert held()[0] == "open" and told("reopened") == "1"
    again = day_panel(owner, client, due)
    owner.shoot("j06-15-phone-asked-to-pay-again")
    words = again.inner_text()
    assert "Η πληρωμή εκκρεμεί ακόμη" in words and why in words, words
    assert (
        again.get_by_role("button", name="Πλήρωσα").count() == 1 and again.locator(".pay-fields").count() == 1
    )
