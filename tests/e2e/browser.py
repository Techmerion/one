"""People and their devices in Chromium, the way the journeys drive the app.

One device is one browser context, holding the device key cookie its activation set and the PIN its person chose
for it (Device.pin), with its own address (X-Real-IP, trusted from the local "edge" as production trusts its proxy).
Actions go
through the pages' own forms and buttons where a person would use them; where a page's script would send JSON, the
request is sent from inside the page with its cookies and CSRF token.

Every page visited is saved at desktop 1440x1000 and phone 390x844 into docs/evidence/e2e/ and checked with axe-core;
serious and critical findings are kept for the run's summary. Links, keys and cookies
are never printed or saved; a PIN is typed into its field, shown as dots, and never printed either.
"""

import base64
import json
import re
import secrets
import time

from .stack import ORIGIN, ROOT

DESKTOP = {"width": 1440, "height": 1000}
PHONE = {"width": 390, "height": 844}
EVIDENCE = ROOT / "docs" / "evidence" / "e2e"
AXE = (ROOT / "node_modules" / "axe-core" / "axe.min.js").read_text(encoding="utf-8")
# What each POST the page's scripts sent was answered, kept in the tab's sessionStorage before the script sees it: the
# answer survives the page moving on, and no request is intercepted (route handlers under the sync API stalled a run).
RECORDER = """(() => { const send = window.fetch; window.fetch = async function (input, init) {
  const response = await send.apply(this, arguments);
  try { if (String((init && init.method) || (input && input.method) || "GET").toUpperCase() === "POST") {
    const list = JSON.parse(sessionStorage.getItem("e2e-answers") || "[]");
    list.push({url: response.url, status: response.status, body: await response.clone().text()});
    sessionStorage.setItem("e2e-answers", JSON.stringify(list.slice(-5))); } } catch (_) {}
  return response; }; })();"""
TAKE_ANSWER = """(part) => { try { const list = JSON.parse(sessionStorage.getItem("e2e-answers") || "[]");
  const hit = list.filter(a => a.url.split(/[?#]/)[0].includes(part)).pop();
  if (hit) sessionStorage.removeItem("e2e-answers"); return hit || null; } catch (_) { return null; } }"""


def valid_afm(prefix8: str) -> str:
    total = sum(int(d) * 2 ** (8 - i) for i, d in enumerate(prefix8))
    return prefix8 + str(total % 11 % 10)


def synthetic_afm() -> str:
    return valid_afm("9" + "".join(str(secrets.randbelow(10)) for _ in range(7)))


class Evidence:
    """Screenshots and axe findings of the run."""

    def __init__(self, axe_path=None, copy_path=None):
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        self.axe_path = axe_path or (EVIDENCE / "axe.json")
        self.copy_path = copy_path
        self.axe = {}  # (rule, page name) -> finding
        self.pages = 0
        self.checks = 0

    def shoot(self, device, name):
        page = device.page
        try:
            page.wait_for_load_state("networkidle", timeout=10_000)
        except Exception:
            pass
        sizes = [("phone", PHONE)] if device.mobile else [("desktop", DESKTOP), ("phone", PHONE)]
        for label, size in sizes:
            if page.viewport_size != size:
                page.set_viewport_size(size)
                page.wait_for_timeout(250)
            # A new activation link or office key shown once on the page (its copy box) is masked: never in a file.
            page.screenshot(
                path=str(EVIDENCE / f"{name}--{label}.png"),
                full_page=True,
                mask=[page.locator(".copy-row input")],
                mask_color="#9aa0a6",
            )
            self.check(page, name, label)
        if page.viewport_size != device.size:
            page.set_viewport_size(device.size)
        self.pages += 1

    def check(self, page, name, label):
        try:
            if not page.evaluate("typeof window.axe !== 'undefined'"):
                page.evaluate(AXE + "\n;0")
            # Bounded inside the page too: page.evaluate itself never times out.
            # Measured once the page is still: a toast or a section fading in (opacity) reads as low contrast.
            result = page.evaluate("""async () => {
                await Promise.race([Promise.all(document.getAnimations().map(a => a.finished.catch(() => null))),
                                    new Promise(resolve => setTimeout(resolve, 3000))]);
                const r = await Promise.race([axe.run(document, {resultTypes: ["violations"]}),
                    new Promise((_, reject) => setTimeout(() => reject(new Error("axe timeout")), 30000))]);
                return r.violations.filter(v => v.impact === "serious" || v.impact === "critical").map(v => ({
                    id: v.id, impact: v.impact, help: v.help,
                    targets: v.nodes.slice(0, 5).map(n => n.target.join(" ")), count: v.nodes.length}));
            }""")
            self.checks += 1
        except Exception as exc:  # an axe failure is recorded, never a journey failure
            result = [
                {"id": "axe-error", "impact": "n/a", "help": type(exc).__name__, "targets": [], "count": 0}
            ]
        path = re.sub(
            r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
            "<id>",
            page.url.split("#")[0].replace(ORIGIN, ""),
        )
        for v in result:
            key = (v["id"], path)
            item = self.axe.setdefault(key, {**v, "path": path, "pages": [], "sizes": []})
            if name not in item["pages"]:
                item["pages"].append(name)
            if label not in item["sizes"]:
                item["sizes"].append(label)

    def save(self):
        findings = sorted(self.axe.values(), key=lambda f: (f["impact"] != "critical", f["id"], f["path"]))
        payload = json.dumps(
            {"pages_shot": self.pages, "axe_runs": self.checks, "serious_or_critical": findings},
            ensure_ascii=False,
            indent=1,
        )
        self.axe_path.parent.mkdir(parents=True, exist_ok=True)
        self.axe_path.write_text(payload, encoding="utf-8", newline="\n")
        if self.copy_path and self.copy_path != self.axe_path:
            self.copy_path.parent.mkdir(parents=True, exist_ok=True)
            self.copy_path.write_text(payload, encoding="utf-8", newline="\n")
        return findings


class Device:
    """One device of one person."""

    open = []

    def __init__(self, browser, evidence, label, size="desktop", user_agent=None):
        """`user_agent`: another browser's name for the pages (the Windows app's, a Windows browser's)."""
        self.label = label
        self.pin = None  # chosen at activation (activate), typed at each sign-in (sign_in)
        self.mobile = size == "phone"
        self.size = PHONE if self.mobile else DESKTOP
        self.ip = (
            "198.51.100.%d" % (secrets.randbelow(250) + 2)
            if not self.mobile
            else "203.0.113.%d" % (secrets.randbelow(250) + 2)
        )
        self.evidence = evidence
        self.context = browser.new_context(
            viewport=self.size,
            is_mobile=self.mobile,
            has_touch=self.mobile,
            locale="el-GR",
            timezone_id="Europe/Athens",
            device_scale_factor=2 if self.mobile else 1,
            accept_downloads=True,
            extra_http_headers={"X-Real-IP": self.ip},
            user_agent=user_agent,
        )
        self.context.add_init_script(RECORDER)
        self.context.grant_permissions(["clipboard-read", "clipboard-write", "microphone"], origin=ORIGIN)
        self.page = self.context.new_page()
        self.page.set_default_timeout(20_000)
        self.page.on("dialog", lambda dialog: dialog.accept())
        self.console_errors = []
        self.page.on("console", lambda m: self.console_errors.append(m.text) if m.type == "error" else None)
        Device.open.append(self)

    def close(self):
        if self in Device.open:
            Device.open.remove(self)
        self.context.close()

    # -- navigation ----------------------------------------------------------------------------------------------
    def goto(self, path, shot=None, expect=200):
        response = self.page.goto(path if path.startswith("http") else ORIGIN + path)
        if response is None:  # the same page with another #anchor: no request was made, so load it again
            response = self.page.reload()
        if expect is not None:
            assert response is not None and response.status == expect, (
                f"{self.label}: GET {path} answered {response.status if response else None}, expected {expect}"
            )
        if shot:
            self.shoot(shot)
        return response

    def shoot(self, name):
        self.evidence.shoot(self, name)

    def body(self):
        return self.page.locator("body").inner_text()

    # -- requests as the page's scripts send them ----------------------------------------------------------------
    def fetch(self, path, data=None, files=None, method="POST"):
        """(status, parsed JSON or text). `files`: {field: (name, mime, bytes)}."""
        self.page.wait_for_load_state()  # never inside a page that is still being replaced
        upload = {
            k: {"name": v[0], "mime": v[1], "b64": base64.b64encode(v[2]).decode()}
            for k, v in (files or {}).items()
        }
        status, text = self.page.evaluate(
            """async ([path, method, data, upload]) => {
            const csrf = decodeURIComponent((document.cookie.split("; ").find(x => x.startsWith("csrftoken=")) || "=").split("=")[1]);
            const headers = {"X-CSRFToken": csrf, "Accept": "application/json"};
            let body;
            if (method === "GET") body = undefined;
            else if (Object.keys(upload).length) {
                body = new FormData();
                for (const [k, v] of Object.entries(data || {})) body.append(k, typeof v === "string" ? v : JSON.stringify(v));
                for (const [k, f] of Object.entries(upload)) {
                    const bytes = Uint8Array.from(atob(f.b64), c => c.charCodeAt(0));
                    body.append(k, new Blob([bytes], {type: f.mime}), f.name);
                }
            } else { body = JSON.stringify(data || {}); headers["Content-Type"] = "application/json"; }
            const r = await fetch(path, {method, credentials: "same-origin", headers, body, cache: "no-store"});
            return [r.status, await r.text()];
        }""",
            [path, method, data or {}, upload],
        )
        try:
            return status, json.loads(text)
        except ValueError:
            return status, text

    def post(self, path, data=None, files=None, expect=(200, 201)):
        status, body = self.fetch(path, data, files)
        assert status in expect, f"{self.label}: POST {path} answered {status}: {str(body)[:300]}"
        return body

    def submit(self, button, url_part, expect_ok=True):
        """Press a form's button (a data-async form) and return (status, JSON) of the request it sent. The answer is
        read from the tab's record of it (RECORDER): the page may move on at once, after which its body is gone."""
        self.page.evaluate("sessionStorage.removeItem('e2e-answers'); document.e2eSubmitting = true")
        button.click()
        deadline = time.monotonic() + 30
        while True:
            try:
                answer = self.page.evaluate(TAKE_ANSWER, url_part)
            except Exception:  # the page is being replaced by the one the answer sent it to
                answer = None
            if answer:
                break
            assert time.monotonic() < deadline, f"{self.label}: no answer to a POST to {url_part}"
            self.page.wait_for_timeout(100)
        status, raw = answer["status"], answer["body"]
        try:
            body = json.loads(raw)
        except ValueError:
            body = raw
        if expect_ok:
            assert status < 400, f"{self.label}: {url_part} answered {status}: {str(body)[:300]}"
        if isinstance(body, dict) and status < 400 and str(body.get("redirect", "")).startswith("/"):
            # A same-page redirect updates the fragment before reloading. The old document can already
            # match both the URL and networkidle. Wait for its replacement before reading the new page.
            target = body["redirect"].split("#")[0]
            self.page.wait_for_function("() => !document.e2eSubmitting", timeout=20_000)
            self.page.wait_for_url(lambda url: url.split("#")[0].endswith(target), timeout=20_000)
            self.page.wait_for_load_state("networkidle")
        return status, body

    # -- devices -------------------------------------------------------------------------------------------------
    def activate(self, link, shot=None, label=None, pin=None):
        """Open the one-time link, accept the terms and choose the device's PIN, typed twice (kept as self.pin for its
        sign-ins); returns the page landed on. A device that already is the person's, signed in, is asked for none."""
        self.page.goto(link)
        if shot:
            self.shoot(shot)
        if label is not None:
            self.page.locator("#activation-form [name=label]").fill(label)
        with self.page.expect_response(lambda r: "/auth/activation/start/" in r.url, timeout=30_000) as info:
            self.page.locator("#activation-form button").click()
        assert info.value.ok, f"{self.label}: the activation answered {info.value.status}"
        if self.asked_for_pin():
            done = self.choose_pin(pin, shot=f"{shot}-pin" if shot else None)
            assert done.ok, f"{self.label}: the PIN step answered {done.status}"
        try:
            self.page.wait_for_url(lambda url: "/activate/" not in url, timeout=30_000)
        except Exception:
            raise AssertionError(f"{self.label}: the activation stopped: {self.error()}") from None
        self.page.wait_for_load_state("networkidle")
        return self.page.url

    def asked_for_pin(self):
        """After «Αποδέχομαι και ενεργοποιώ»: whether the page asks for the new device's PIN. A device that already is
        the person's, signed in, moves on by itself; a refused link stays on the page, with its reason."""
        form = self.page.locator("#pin-form")
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                if "/activate/" not in self.page.url:
                    return False
                if form.is_visible():
                    return True
                if self.error():
                    return False
            except Exception:  # the page is being replaced by the one it moves on to
                pass
            self.page.wait_for_timeout(100)
        raise AssertionError(f"{self.label}: no PIN step, no page and no reason after the activation")

    def choose_pin(self, pin=None, shot=None):
        """Type the PIN twice on the PIN step and press its button; the step's answer. Kept as self.pin once taken."""
        chosen = pin or "%06d" % secrets.randbelow(10**6)
        form = self.page.locator("#pin-form")
        form.locator("[name=pin]").fill(chosen)
        form.locator("[name=repeat]").fill(chosen)
        if shot:
            self.shoot(shot)
        before_errors = len(self.console_errors)
        with self.page.expect_response(lambda r: "/auth/activation/pin/" in r.url, timeout=30_000) as info:
            form.locator("button").click()
        if info.value.ok:
            self.pin = chosen
        elif pin is None and info.value.status == 400 and info.value.json().get("error") == "pin_obvious":
            # The browser writes that refusal to its console: only it is dropped, so any other error of the same
            # moment still reaches the journey that reads console_errors.
            self.page.wait_for_timeout(100)
            self.console_errors[before_errors:] = [
                e for e in self.console_errors[before_errors:] if "status of 400" not in e
            ]
            return self.choose_pin(shot=shot)  # the draw fell on a PIN the app refuses as obvious: another
        return info.value

    def error(self):
        """The reason the page shows under its form (#auth-error), or nothing."""
        area = self.page.locator("#auth-error")
        return area.inner_text().strip() if area.count() else ""

    def try_activate(self, link):
        """Open a link, press the button and, when asked, choose a PIN; (status of the first refused request, the
        page's reason) or None if it worked."""
        self.page.goto(link)
        statuses = []
        self.page.on("response", lambda r: statuses.append((r.url, r.status)) if "/auth/" in r.url else None)
        self.page.locator("#activation-form button").click()
        try:
            if self.asked_for_pin():
                self.choose_pin()
            self.page.wait_for_url(lambda url: "/activate/" not in url, timeout=8_000)
            return None
        except Exception:
            refused = [s for u, s in statuses if s >= 400]
            return (refused[0] if refused else None), self.error()

    def sign_in(self, pin=None):
        """The start page's sign-in, as a person whose session ended: the device's PIN, or `pin`; the answer's
        status."""
        self.page.goto(ORIGIN + "/")
        self.page.locator("#pin-login [name=pin]").fill(pin or self.pin or "")
        with self.page.expect_response(lambda r: "/auth/login/" in r.url, timeout=30_000) as info:
            self.page.locator("#pin-login button").click()
        return info.value.status

    def sign_out_session(self):
        """The session ends (12 hours pass, the browser is closed): the session cookie goes, the device key stays."""
        cookies = [c for c in self.context.cookies() if c["name"] != "techmerion_session"]
        self.context.clear_cookies()
        self.context.add_cookies(cookies)

    def press(self, button):
        """Press a button that posts (any form) and return the response to the POST it made, wherever it went."""
        with self.page.expect_response(
            lambda r: r.request.method == "POST" and r.url.startswith(ORIGIN), timeout=20_000
        ) as info:
            button.click()
        return info.value

    def feedback(self):
        """What the page said after the last action (its #feedback line)."""
        return self.page.locator("#feedback").inner_text()
