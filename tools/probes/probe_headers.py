"""Area 7: response headers. CSP and frame-ancestors, HSTS where expected (production over https), cookie flags,
no-store on private pages, X-Robots-Tag, CORS, and caching of private pages.

    python tools/probes/probe_headers.py
"""

import re
import subprocess
import sys
import uuid
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
from common import BASE, Probe  # noqa: E402

P = Probe("7 headers")

PRODUCTION_CHECK = r"""
import os
os.environ.update(TECHMERION_MODE='test')
import django; os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings'); django.setup()
from django.test import Client, override_settings
with override_settings(SECURE_HSTS_SECONDS=31536000, SECURE_HSTS_INCLUDE_SUBDOMAINS=True,
                       SECURE_PROXY_SSL_HEADER=('HTTP_X_FORWARDED_PROTO','https'), SESSION_COOKIE_SECURE=True,
                       CSRF_COOKIE_SECURE=True, SECURE_SSL_REDIRECT=True, ALLOWED_HOSTS=['one.example.test']):
    c = Client(HTTP_HOST='one.example.test')
    r = c.get('/health/', HTTP_X_FORWARDED_PROTO='https')
    print('HSTS=' + r.headers.get('Strict-Transport-Security', ''))
    r = c.get('/health/')
    print('PLAIN=' + str(r.status_code) + ' ' + r.headers.get('Location', ''))
    r = c.get('/', HTTP_X_FORWARDED_PROTO='https')
    print('CSRFCOOKIE=' + str(r.cookies.get('csrftoken').output() if r.cookies.get('csrftoken') else ''))
"""


def main():
    w = common.load_world()
    A = w["clients"]["A"]
    owner = common.client(w, "ownerA")
    admin = common.client(w, "admin")
    anon = requests.Session()
    pages = {
        "home": (anon, "/"),
        "health": (anon, "/health/"),
        "terms": (anon, "/terms/"),
        "security": (anon, "/security/"),
        "activate": (anon, f"/activate/{uuid.uuid4()}/"),
        "404": (anon, "/nothing-here/"),
        "client today": (owner, f"/b/{A['id']}/"),
        "client messages": (owner, f"/b/{A['id']}/messages/"),
        "client documents": (owner, f"/b/{A['id']}/documents/"),
        "office start": (admin, "/office/"),
        "office client": (admin, f"/b/{A['id']}/office/"),
        "office settings": (admin, "/office/settings/"),
        "calendar": (owner, f"/b/{A['id']}/calendar.ics"),
        "refused JSON": (owner, f"/b/{uuid.uuid4()}/"),
        "document view": (owner, f"/b/{A['id']}/documents/{A['doc']}/view/"),
        "document download": (owner, f"/b/{A['id']}/documents/{A['doc']}/download/"),
        "push worker": (anon, "/push-worker.js"),
    }
    for name, (c, path) in pages.items():
        r = c.get(
            BASE + path if path.startswith("/") and c is anon else path,
            headers={"Accept": "text/html"},
            allow_redirects=False,
        )
        h = r.headers
        csp = h.get("Content-Security-Policy", "")
        fa = "frame-ancestors 'self'" if name == "document view" else "frame-ancestors 'none'"
        P.check(f"{name}: CSP with {fa}", fa in csp, csp[:80] or "no CSP")
        script = next((part.strip() for part in csp.split(";") if part.strip().startswith("script-src")), "")
        P.check(
            f"{name}: no unsafe script-src",
            "unsafe-eval" not in script and ("unsafe-inline" not in script),
            script,
        )
        P.check(
            f"{name}: Cache-Control no-store",
            "no-store" in h.get("Cache-Control", ""),
            h.get("Cache-Control", ""),
        )
        P.check(
            f"{name}: X-Robots-Tag noindex", "noindex" in h.get("X-Robots-Tag", ""), h.get("X-Robots-Tag", "")
        )
        P.check(
            f"{name}: nosniff and referrer same-origin",
            h.get("X-Content-Type-Options") == "nosniff" and h.get("Referrer-Policy") == "same-origin",
            f"{h.get('X-Content-Type-Options')} {h.get('Referrer-Policy')}",
        )
        P.check(
            f"{name}: no CORS allowance",
            "Access-Control-Allow-Origin" not in h,
            h.get("Access-Control-Allow-Origin", ""),
        )
        P.check(
            f"{name}: no ETag/Last-Modified on a private answer",
            not (h.get("ETag") or h.get("Last-Modified")),
            f"{h.get('ETag')} {h.get('Last-Modified')}",
        )
        P.check(f"{name}: no HSTS over plain http (test mode)", "Strict-Transport-Security" not in h)
        if r.status_code >= 500:
            P.check(f"{name}: no server error", False, str(r.status_code))
    # Static files: hashed and cacheable, the same security headers.
    home = anon.get(BASE + "/").text
    static = re.search(r'(/static/[^"\']+\.(?:css|js))', home)
    if static:
        r = anon.get(BASE + static.group(1))
        P.check(
            "static: cacheable (max-age) and nosniff",
            "max-age" in r.headers.get("Cache-Control", "")
            and r.headers.get("X-Content-Type-Options") == "nosniff",
            r.headers.get("Cache-Control", ""),
        )
        P.check("static: CORP same-origin", r.headers.get("Cross-Origin-Resource-Policy") == "same-origin")
    # The API answers.
    r = common.api_client(w["keys"]["clients:read"]).get(BASE + "/api/office/clients/")
    P.check(
        "API: no-store and no CORS",
        "no-store" in r.headers.get("Cache-Control", "") and "Access-Control-Allow-Origin" not in r.headers,
    )
    r = requests.options(
        BASE + "/api/office/clients/",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization",
        },
    )
    P.check(
        "API: a cross-origin preflight is not allowed",
        "Access-Control-Allow-Origin" not in r.headers,
        str(r.status_code),
    )

    # Cookies, as the browser stored them at activation (flags from Set-Cookie).
    cookies = {c["name"]: c for c in w["sessions"]["ownerA"]}
    session = cookies.get("techmerion_session") or cookies.get("__Host-techmerion")
    P.check(
        "session cookie: HttpOnly, SameSite=Lax, path /",
        session and session["httpOnly"] and session["sameSite"] == "Lax" and session["path"] == "/",
        str({k: session[k] for k in ("httpOnly", "sameSite", "path")} if session else None),
    )
    b = cookies.get("device_binding")
    P.check(
        "device_binding cookie: HttpOnly, SameSite=Lax",
        b and b["httpOnly"] and b["sameSite"] == "Lax",
        str(b and b["sameSite"]),
    )
    k = cookies.get("device_key")
    P.check(
        "device_key cookie: HttpOnly, path /auth/ only, long-lived",
        k and k["httpOnly"] and k["path"] == "/auth/",
        str(k and k["path"]),
    )
    c = cookies.get("csrftoken")
    P.check("csrftoken cookie: SameSite=Strict", c and c["sameSite"] == "Strict", str(c and c["sameSite"]))
    named = re.findall(
        r'^(\w+) = "(__Host-[^"]+)" if MODE == "production"',
        (common.ROOT / "config" / "settings.py").read_text(encoding="utf-8"),
        re.M,
    )
    P.check(
        "cookie names in production: session, CSRF and device binding all __Host- (D7)",
        {name for name, _ in named} == {"SESSION_COOKIE_NAME", "CSRF_COOKIE_NAME", "DEVICE_BINDING_COOKIE"},
        str(named),
    )

    # Production over https: HSTS and redirect, through Django's own middleware with the production values.
    out = subprocess.run(
        [common.PY, "-c", PRODUCTION_CHECK],
        env=common.env("app"),
        cwd=common.ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    lines = dict(line.split("=", 1) for line in out.stdout.splitlines() if "=" in line)
    P.check(
        "production: HSTS one year with subdomains over https",
        "max-age=31536000" in lines.get("HSTS", "") and "includeSubDomains" in lines.get("HSTS", ""),
        lines.get("HSTS", out.stderr[-200:]),
    )
    P.check(
        "production: plain http redirected to https",
        lines.get("PLAIN", "").startswith("301 https://"),
        lines.get("PLAIN"),
    )
    P.check(
        "production: csrftoken Secure",
        "Secure" in lines.get("CSRFCOOKIE", ""),
        lines.get("CSRFCOOKIE", "")[:120],
    )

    # Private pages after sign-out: the browser keeps nothing (no-store) and the old session is dead.
    r = owner.get(f"/b/{A['id']}/messages/", headers={"Accept": "text/html"})
    P.check(
        "private page: Vary or no-store prevents shared caching",
        "no-store" in r.headers.get("Cache-Control", "") or "Cookie" in r.headers.get("Vary", ""),
    )
    # Signed out for real, then the old cookies sent again (owner B: no later probe uses that session).
    B = w["clients"]["B"]
    out = common.client(w, "ownerB").post_json("/auth/logout/", {})
    # Asked as the page's scripts ask (JSON): a browser asking for HTML is shown the sign-in page instead, also 200.
    replay = common.client(w, "ownerB").get(f"/b/{B['id']}/messages/")
    P.check(
        "after sign-out the old session cookie opens no private page",
        out.status_code == 200 and replay.status_code == 401,
        f"sign-out {out.status_code}, replay {replay.status_code}",
    )
    return P.done()


if __name__ == "__main__":
    sys.exit(main())
