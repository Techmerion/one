"""Journey 16: the One PIN. The office's link activates the device and
the person chooses a PIN of 6 digits, typed twice; each sign-in asks for it. The same in a browser (a Mac's Safari,
which has no app of ours) and inside the Windows app: no Windows Hello, no window of Windows'. A wrong PIN says how
many tries are left; the fifth in a row locks the device and its person is told; only a new link from the office
activates it again. A device with no working key is asked for no PIN: its start page says how it is activated.

On Windows the link activates the app and never the browser where the server offers the app (rule
DEVICE-12, tests/rules/test_device.py). This run's server offers none, so its other journeys' browsers still
activate."""

from .browser import Device
from .test_j08_people_devices import device_link

MAC = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Safari/605.1.15"
WINDOWS = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
APP = WINDOWS + " TechmerionOne/1.0.10.0"  # as the Windows app names itself to the pages
DIFFER = "Τα δύο PIN δεν είναι ίδια"  # static/auth.js, as services.PIN_MISMATCH
FOUR_LEFT = "Μένουν 4 προσπάθειες"  # services._wrong_pin
LOCKED = "Η συσκευή κλειδώθηκε μετά από 5 λάθος PIN"  # services.PIN_LOCKED
TOLD = "μετά από 5 λάθος PIN"  # notifications/security.py PIN_LOCK


def wrong(pin):
    """Six digits that are not `pin`."""
    return f"{(int(pin) + 1) % 10**6:06d}"


def focused(device):
    return device.page.evaluate("document.activeElement && document.activeElement.name")


def test_the_one_pin_in_a_browser_and_in_the_windows_app(office, make_client, stack, browser, evidence):
    desk = office.admin

    # In a browser, on a Mac: the link, «Αποδέχομαι και ενεργοποιώ», then the PIN step in its place. Two different
    # PINs are stopped on the page; the same one twice activates the device.
    client = make_client("desktop")
    pc = Device(browser, evidence, "owner's Mac, Safari", "desktop", user_agent=MAC)
    try:
        # Never activated, the start page asks for no PIN: it says how the device is activated.
        pc.goto("/")
        pc.page.locator("#not-activated [data-in-browser]").wait_for()
        assert pc.page.locator("#pin-login").is_hidden(), "no PIN is asked of a device that has none"
        pc.shoot("j16-00-browser-not-activated")
        pc.page.goto(device_link(desk, client, client.owner_email, None))
        pc.page.locator(
            "#on-mac"
        ).wait_for()  # Safari's own steps; the Windows app's are not for this computer
        assert pc.page.locator("#open-in-app").is_hidden()
        pc.page.locator("#activation-form button").click()
        assert pc.asked_for_pin(), "a new device is asked for its PIN"
        assert pc.page.locator("#activation-form").is_hidden(), "the PIN step takes the form's place"
        assert focused(pc) == "pin", "the cursor waits in the PIN field"
        pc.shoot("j16-01-browser-pin-step")
        form = pc.page.locator("#pin-form")
        form.locator("[name=pin]").fill("482915")
        form.locator("[name=repeat]").fill("482916")
        form.locator("button").click()
        pc.page.locator("#auth-error", has_text=DIFFER).wait_for()
        assert focused(pc) == "repeat", "the second field is emptied and waits"
        pc.shoot("j16-02-browser-pins-differ")
        assert pc.choose_pin("482915").ok
        pc.page.wait_for_url(lambda url: "/activate/" not in url, timeout=30_000)
        assert pc.page.url.rstrip("/").endswith(client.id), pc.page.url

        # A new session on the same device: the start page asks for the PIN; a wrong one says how many tries are left.
        pc.sign_out_session()
        assert pc.sign_in(wrong(pc.pin)) == 401
        pc.page.locator("#auth-error", has_text=FOUR_LEFT).wait_for()
        assert focused(pc) == "pin", "the field is emptied and waits again"
        pc.shoot("j16-03-browser-wrong-pin")
        assert pc.sign_in() == 200
        pc.page.wait_for_url(lambda url: client.id in url, timeout=30_000)
    finally:
        pc.close()

    # Inside the Windows app: the same steps. Its start page has nothing for the app to press on its own (it pressed
    # the passkey button), only the PIN field, which has the cursor.
    other = make_client("desktop")
    app = Device(browser, evidence, "owner's PC, Windows app", "desktop", user_agent=APP)
    try:
        # Just installed, the app asks for no PIN either: it sends the person to the link's «Άνοιγμα στην εφαρμογή».
        app.goto("/")
        app.page.locator("#not-activated [data-in-app]").wait_for()
        assert (
            app.page.locator("#pin-login").is_hidden() and app.page.locator("[data-in-browser]").is_hidden()
        )
        app.shoot("j16-03b-app-not-activated")
        landed = app.activate(device_link(desk, other, other.owner_email, None), shot="j16-04-app-activation")
        assert landed.rstrip("/").endswith(other.id), landed
        app.sign_out_session()
        app.goto("/", shot="j16-05-app-sign-in")
        assert app.page.locator("#pin-login").is_visible() and app.page.locator("#not-activated").is_hidden()
        assert app.page.locator("#passkey-login").count() == 0
        assert focused(app) == "pin"

        # If a device loses approval after the sign-in form opened (`device_not_approved`), the PIN form must hide
        # immediately rather than inviting another PIN attempt.
        app.page.evaluate(
            """() => { const real = window.fetch; window.fetch = function (input, init) {
              if (!String((input && input.url) || input).includes('/auth/login/')) return real.apply(this, arguments);
              window.fetch = real;
              return Promise.resolve(new Response(JSON.stringify({error:'device_not_approved',message:'Δεν έχει ενεργοποιηθεί.'}), {status: 401}));
            }; }"""
        )
        app.page.locator("#pin-login [name=pin]").fill("112233")
        app.page.locator("#pin-login button").click()
        app.page.locator("#not-activated [data-in-app]").wait_for()
        assert app.page.locator("#pin-login").is_hidden()
        app.goto("/")
        assert app.page.locator("#pin-login").is_visible()

        # Five wrong PINs in a row lock the device; the right one no longer opens it; the person is told on their other
        # device; the office's new link activates it again, with a new PIN.
        right = app.pin
        for _ in range(4):
            assert app.sign_in(wrong(right)) == 401
        assert app.sign_in(wrong(right)) == 401
        app.page.locator("#auth-error", has_text=LOCKED).wait_for()
        # At once, with no reload: the form is gone, the reason stays, and the page says how the device is activated.
        app.page.locator("#not-activated [data-in-app]").wait_for()
        assert (
            app.page.locator("#pin-login").is_hidden()
            and LOCKED in app.page.locator("#auth-error").inner_text()
        )
        app.shoot("j16-06-app-locked-after-five")
        # Locked, it has no PIN to ask for any more: its start page says so after a reload too (the right PIN, typed
        # too late, is refused in tests/rules/test_device.py).
        app.goto("/")
        app.page.locator("#not-activated [data-in-app]").wait_for()
        assert app.page.locator("#pin-login").is_hidden()
        app.shoot("j16-06b-app-locked-asks-no-pin")
        stack.wait_jobs()
        other.owner.goto(f"{other.path}notifications/", shot="j16-07-owner-told-of-the-lock")
        assert TOLD in other.owner.body()
        landed = app.activate(device_link(desk, other, other.owner_email, None))
        assert landed.rstrip("/").endswith(other.id), landed
        app.sign_out_session()
        assert app.sign_in() == 200
    finally:
        app.close()
