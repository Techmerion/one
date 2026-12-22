"""Live end-to-end journeys: the real app (web server, files worker, courier, sweep) on its own database, driven by
people in Chromium. Off unless TECHMERION_E2E=1, so the normal suite never collects or starts a live server.

    .venv/Scripts/python.exe tests/e2e/run.py            # everything; extra pytest arguments pass through

See tests/e2e/stack.py for what runs and tests/e2e/browser.py for how people and devices are driven."""

import os
from types import SimpleNamespace

import pytest

ENABLED = os.getenv("TECHMERION_E2E") == "1"
# A release run (tools/release_check.py): check_security must pass, and a serious or critical accessibility finding,
# or a check that did not run, fails the run unless tests/e2e/axe_waivers.json waives it with a reason.
RELEASE = os.getenv("TECHMERION_RELEASE") == "1"
collect_ignore_glob = [] if ENABLED else ["test_*.py"]

OFFICE_ADMIN = "office.admin@example.test"
SIZES = ["desktop", "phone"]
SUBMIT = "button:not([type=button])"  # a form's own button, not its «Τι σημαίνει αυτό;» tips


@pytest.fixture(autouse=True)
def isolated():
    """Overrides tests/conftest.py's: that one prepares the in-process rule tests (stand-ins inside this process);
    here everything runs in the live stack's own processes."""
    yield


STUCK_AFTER = float(os.getenv("TECHMERION_E2E_STUCK", "600"))


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    """A journey still running after STUCK_AFTER seconds is stuck: where it waits goes to stderr. (Playwright's sync
    API runs the test in a greenlet, whose stack faulthandler does not show.)"""
    import threading

    timer = threading.Timer(STUCK_AFTER, _print_waiting, args=(item.nodeid,))
    timer.daemon = True
    timer.start()
    try:
        return (yield)
    finally:
        timer.cancel()


def _print_waiting(nodeid):
    import gc
    import sys
    import traceback
    import greenlet

    sys.stderr.write(f"\n{nodeid} still running after {STUCK_AFTER:.0f} s; where it waits:\n")
    for g in gc.get_objects():
        if isinstance(g, greenlet.greenlet) and g.gr_frame is not None:
            sys.stderr.write("".join(traceback.format_stack(g.gr_frame)) + "\n")
    sys.stderr.flush()


@pytest.fixture(scope="session")
def stack(tmp_path_factory):
    from datetime import datetime
    from .stack import ROOT, Stack

    run = Stack(ROOT / ".runtime" / "e2e" / datetime.now().strftime("%Y%m%d-%H%M%S"))
    try:
        run.start()
        yield run
    finally:
        run.stop()


@pytest.fixture(scope="session")
def browser(stack):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        from pathlib import Path

        # The full Chromium Playwright downloaded, in its new headless mode. On a
        # computer without it, TECHMERION_E2E_CHROME names another Chromium browser to run headless.
        chrome = os.getenv("TECHMERION_E2E_CHROME") or next(
            iter(
                sorted(
                    (Path.home() / "AppData/Local/ms-playwright").glob("chromium-*/chrome-win64/chrome.exe"),
                    reverse=True,
                )
            ),
            None,
        )
        # A fake microphone (a tone), so a voice note is recorded the way a person records one.
        chromium = p.chromium.launch(
            executable_path=str(chrome) if chrome else None,
            args=["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream"],
        )
        yield chromium
        chromium.close()


def _is_full_release_run(request) -> bool:
    from pathlib import Path

    if not RELEASE:
        return False
    if request.config.option.keyword or request.config.option.markexpr:
        return False
    expected = {p.resolve() for p in Path(__file__).parent.glob("test_*.py")}
    collected = {Path(str(item.path)).resolve() for item in request.session.items}
    return bool(expected) and expected.issubset(collected)


@pytest.fixture(scope="session")
def evidence(request, stack):
    from .browser import EVIDENCE, Evidence

    run_axe = stack.dir / "axe.json"
    if _is_full_release_run(request):
        item = Evidence(axe_path=EVIDENCE / "axe.json", copy_path=run_axe)
    else:
        item = Evidence(axe_path=run_axe)
    yield item
    UNWAIVED.extend(unwaived(item.save()))


UNWAIVED = []


def unwaived(findings):
    """The findings no waiver names by rule and page (each waiver: `id`, `path` and the `reason` it is accepted)."""
    import json
    from pathlib import Path

    path = Path(__file__).with_name("axe_waivers.json")
    waivers = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    waived = {(w["id"], w["path"]) for w in waivers if w.get("reason")}
    return [f for f in findings if (f["id"], f["path"]) not in waived]


def pytest_sessionfinish(session, exitstatus):
    if RELEASE and UNWAIVED:
        import sys

        sys.stderr.write("\nRelease run: serious or critical accessibility findings (evidence axe.json):\n")
        for f in UNWAIVED:
            sys.stderr.write(
                f"- {f['impact']} {f['id']} on {f['path']}: {f['help']} ({', '.join(f['pages'])})\n"
                f"  Elements: {', '.join(f['targets'])}\n"
            )
        session.exitstatus = 1


@pytest.fixture(scope="session")
def office(stack, browser, evidence):
    """The office: bootstrapped once (bootstrap_office, as on a new server), its first administrator activated on a
    desktop with the PIN chosen for it. Journey 1 checks what this did; the others use it."""
    from .browser import Device, valid_afm

    out = stack.manage(
        "bootstrap_office",
        "--firm",
        "SYNTHETIC Λογιστικό Γραφείο Δοκιμών",
        "--business",
        "SYNTHETIC Γραφείο (ο χώρος του γραφείου)",
        "--afm",
        valid_afm("80000001"),
        "--email",
        OFFICE_ADMIN,
    ).stdout
    link = next(line.strip() for line in out.splitlines() if "/activate/" in line)
    import re

    firm_id, own_space = re.search(r"firm ([0-9a-f-]{36}), business ([0-9a-f-]{36})", out).groups()
    stack.start_ai_worker(firm_id, own_space)
    desk = Device(browser, evidence, "office admin", "desktop")
    landed = desk.activate(link, shot="j01-01-office-admin-activation")
    desk.shoot("j01-02-office-start")
    return SimpleNamespace(
        admin=desk, email=OFFICE_ADMIN, landed=landed, clients=[], firm_id=firm_id, own_space=own_space
    )


@pytest.fixture(scope="session")
def make_client(stack, browser, evidence, office):
    """A new client made by the office administrator on «Νέος πελάτης», its owner invited by email, and the owner's
    device (desktop or phone) activated from the link in that email. `shots`: a prefix to save each step under."""
    from .browser import Device, synthetic_afm

    made = []

    def make(size="desktop", name=None, shots=None, kads="56.10"):
        desk = office.admin
        n = len(office.clients) + 1
        name = name or f"SYNTHETIC Πελάτης {n} ΙΚΕ"
        afm = synthetic_afm()
        owner_email = f"owner{n}-{afm}@example.test"
        desk.goto("/office/clients/")
        form = desk.page.locator("form[action='/office/clients/']")
        form.locator("[name=name]").fill(name)
        form.locator("[name=afm]").fill(afm)
        form.locator("[name=owner_email]").fill(owner_email)
        form.locator("[name=kads]").fill(kads)
        before = len(stack.mails())
        status, body = desk.submit(form.locator(SUBMIT), "/office/clients/")
        assert status == 201 and body["email"], body.get("message")
        if shots:
            desk.page.locator(".link-panel").wait_for()
            desk.shoot(f"{shots}-office-new-client-made")
        link = stack.link_for(owner_email, after=before)
        assert link == body["activation_url"], "the emailed link is the one the office was shown"
        owner = Device(browser, evidence, f"owner of {name}", size)
        landed = owner.activate(link, shot=f"{shots}-owner-activation" if shots else None)
        client = SimpleNamespace(
            id=body["business_id"],
            name=name,
            afm=afm,
            owner_email=owner_email,
            owner=owner,
            landed=landed,
            path=f"/b/{body['business_id']}/",
        )
        office.clients.append(client)
        made.append(owner)
        return client

    yield make
    for device in made:
        device.close()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """On a failure, each open device's page is saved in the run's directory (not the evidence), to see what it saw."""
    outcome = yield
    report = outcome.get_result()
    if report.when == "call" and report.failed and "stack" in item.funcargs:
        from .browser import Device

        run_dir = item.funcargs["stack"].dir
        for n, device in enumerate(Device.open):
            try:
                device.page.screenshot(path=str(run_dir / f"failure-{item.name}-{n}.png"), full_page=True)
            except Exception:
                pass
