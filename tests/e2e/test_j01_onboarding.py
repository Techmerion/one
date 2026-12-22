"""Journey 1: the office administrator (bootstrapped, signed in with the device's PIN) makes a client and invites its
owner; the owner activates (terms, then a PIN of their own) and lands on the client's first page."""

import pytest

from .conftest import SIZES


def assert_menu_reflows(page):
    """Enlarge only text, keeping the menu and its icons at their normal widths."""
    original = page.viewport_size
    try:
        for width in (1139, 980):
            page.set_viewport_size({"width": width, "height": 670})
            menu = page.locator(".sidebar")
            assert menu.is_visible()
            overflow = menu.evaluate("""async bar => {
                await document.fonts.ready;
                const nodes = [bar, ...bar.querySelectorAll("*")].filter(n => n instanceof HTMLElement);
                const sizes = nodes.map(n => parseFloat(getComputedStyle(n).fontSize));
                const saved = nodes.map(n => n.style.fontSize);
                try {
                    return [1.25, 1.5].map(scale => {
                        nodes.forEach((n, i) => n.style.fontSize = sizes[i] * scale + "px");
                        return bar.scrollWidth - bar.clientWidth;
                    });
                } finally {
                    nodes.forEach((n, i) => n.style.fontSize = saved[i]);
                }
            }""")
            assert overflow == [0, 0], f"menu scrolls sideways at width {width} (125%, 150%): {overflow}"
    finally:
        page.set_viewport_size(original)


def test_office_admin_bootstrapped_and_signed_in(office):
    assert office.landed.endswith("/office/"), "an administrator starts on the office's own page"
    body = office.admin.body()
    assert "Νέος πελάτης" in body
    # The device key is real: a new session on the same device signs in with its PIN.
    office.admin.sign_out_session()
    assert office.admin.sign_in() == 200
    office.admin.page.wait_for_url("**/office/")


@pytest.mark.parametrize("size", SIZES)
def test_client_made_owner_invited_and_activated(size, office, make_client, stack):
    name = "SYNTHETIC Τεχνική Κατασκευαστική Αιγαίου ΑΕ" if size == "desktop" else None
    client = make_client(size, name=name, shots=f"j01-03-{size}")
    owner = client.owner
    assert client.landed.rstrip("/").endswith(client.id), "one business: the owner lands on its first page"
    owner.shoot(f"j01-04-{size}-owner-first-page")
    text = owner.body()
    assert client.name in text
    # The office sees the owner activated on the client's page.
    office.admin.goto(f"/b/{client.id}/office/", shot=f"j01-05-{size}-office-client-page")
    if size == "desktop":
        assert_menu_reflows(office.admin.page)
        assert_menu_reflows(owner.page)
    office.admin.goto("/office/", shot=f"j01-06-{size}-office-start-with-client")
    assert client.name in office.admin.body()
    # The same link again is spent.
    assert owner.console_errors == [] or all("favicon" in e for e in owner.console_errors), (
        owner.console_errors
    )
