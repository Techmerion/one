"""Area 6: rate limits and lockouts. Hammer sign-in (/auth/), activation (/activate/ via auth/activation/start/) and
the office API; the limits must hold, stay per address (or per key), and a legitimate user must recover once the
window passes (the window is moved back in the database instead of waiting 5 to 15 minutes).

    python tools/probes/probe_ratelimit.py
"""

import http.client
import json
import sys
import uuid
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
from common import APP_PORT, BASE, Probe, short  # noqa: E402

P = Probe("6 rate limits and lockouts")


def fresh_browser():
    """A cookie-less client with a CSRF cookie, as a browser on the home page."""
    s = requests.Session()
    s.get(BASE + "/")
    s.headers.update(
        {"X-CSRFToken": s.cookies.get("csrftoken", ""), "Origin": BASE, "Content-Type": "application/json"}
    )
    return s


def from_other_address(path, body, cookies, csrf, source="127.0.0.2"):
    """The same POST from another loopback address (another client IP)."""
    conn = http.client.HTTPConnection("127.0.0.1", APP_PORT, timeout=30, source_address=(source, 0))
    conn.request(
        "POST",
        path,
        body=json.dumps(body),
        headers={
            "Content-Type": "application/json",
            "X-CSRFToken": csrf,
            "Origin": BASE,
            "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items()),
        },
    )
    r = conn.getresponse()
    return r.status, r.read()


def first_429(codes):
    return next((i + 1 for i, c in enumerate(codes) if c == 429), None)


WRONG_PIN = '{"pin": "000000"}'  # a sign-in without a device key: refused, counted by address


def reset_windows(prefix_sql="true"):
    common.psql(f"update accounts_ratebucket set reset_at = now() - interval '1 second' where {prefix_sql}")


def main():
    w = common.load_world()
    reset_windows()

    # Sign-in: 30 per address per 15 minutes.
    s = fresh_browser()
    sessions_before = int(common.psql("select count(*) from django_session"))
    codes = [s.post(BASE + "/auth/login/", data=WRONG_PIN).status_code for _ in range(36)]
    sessions_after = int(common.psql("select count(*) from django_session"))
    P.check(
        "auth: the 31st sign-in from one address is refused (429)",
        first_429(codes) == 31,
        f"first 429 at {first_429(codes)}; codes {sorted(set(codes))}",
    )
    P.check(
        "auth: refused calls create no sessions",
        sessions_after - sessions_before <= 1,
        f"{sessions_after - sessions_before} new session rows for 36 anonymous calls",
    )
    legit = fresh_browser()
    r = legit.post(BASE + "/auth/login/", data=WRONG_PIN)
    P.check(
        "auth: another person behind the same address is locked out too (shared NAT)",
        r.status_code == 429,
        short(r),
    )
    status, _ = from_other_address(
        "/auth/login/", {"pin": "000000"}, dict(legit.cookies), legit.cookies.get("csrftoken", "")
    )
    P.check("auth: another address is not affected", status != 429, f"{status}")
    reset_windows()
    r = legit.post(BASE + "/auth/login/", data=WRONG_PIN)
    P.check("auth: after the window the legitimate user gets through", r.status_code != 429, short(r))
    # The signed-in device keeps working while its address is limited (pages are not rate limited).
    for _ in range(31):
        s.post(BASE + "/auth/login/", data=WRONG_PIN)
    r = common.client(w, "ownerA").get(
        f"/b/{w['clients']['A']['id']}/", headers={"Accept": "application/json"}
    )
    P.check(
        "auth: a signed-in session keeps working during a sign-in lockout", r.status_code == 200, short(r)
    )
    reset_windows()

    # Activation: 20 per address per 15 minutes; wrong tokens raise no office alert.
    alerts_before = int(common.psql("select count(*) from businesses_officealert"))
    s = fresh_browser()
    invitation = common.psql(
        "select id from accounts_invitation where used_at is null and revoked_at is null "
        "and expires_at > now() order by created_at desc limit 1"
    ) or str(uuid.uuid4())
    codes = [
        s.post(
            BASE + "/auth/activation/start/",
            data=json.dumps({"invitation_id": invitation, "token": "wrong" + str(i), "terms_version": "x"}),
        ).status_code
        for i in range(25)
    ]
    P.check(
        "activation: the 21st start from one address is refused (429)",
        first_429(codes) == 21,
        f"first 429 at {first_429(codes)}; codes {sorted(set(codes))}",
    )
    codes = [
        s.post(
            BASE + "/auth/activation/start/",
            data=json.dumps({"invitation_id": str(uuid.uuid4()), "token": "x", "terms_version": "x"}),
        ).status_code
        for _ in range(3)
    ]
    P.check("activation: unknown invitations are limited the same", set(codes) == {429}, f"{codes}")
    alerts_after = int(common.psql("select count(*) from businesses_officealert"))
    P.check(
        "activation: wrong tokens raise no office alert",
        alerts_after == alerts_before,
        f"+{alerts_after - alerts_before}",
    )
    page = requests.get(BASE + f"/activate/{invitation}/")
    P.check(
        "activation page itself still opens (GET is not the limited step)",
        page.status_code == 200,
        short(page),
    )
    reset_windows()
    r = s.post(
        BASE + "/auth/activation/start/",
        data=json.dumps({"invitation_id": invitation, "token": "wrong", "terms_version": "x"}),
    )
    P.check("activation: after the window the address gets an answer again", r.status_code != 429, short(r))

    # Office API: 240 calls a minute per key, 30 refused keys per 5 minutes per address.
    reset_windows()
    key = common.api_client(w["keys"]["clients:read"])
    other = common.api_client(w["keys"]["content:read"])
    codes = [key.get(BASE + "/api/office/").status_code for _ in range(250)]
    P.check(
        "API: the 241st call of one key in a minute is refused (429)",
        first_429(codes) == 241,
        f"first 429 at {first_429(codes)}",
    )
    r = other.get(BASE + "/api/office/")
    P.check("API: another key is not affected", r.status_code == 200, short(r))
    reset_windows()
    r = key.get(BASE + "/api/office/")
    P.check("API: the key recovers after the minute", r.status_code == 200, short(r))
    bad = common.api_client("tmk_" + "x" * 43)
    codes = [bad.get(BASE + "/api/office/").status_code for _ in range(35)]
    P.check(
        "API: the 31st refused key from one address gets 429",
        first_429(codes) == 31,
        f"first 429 at {first_429(codes)}",
    )
    r = key.get(BASE + "/api/office/")
    P.check("API: a valid key from that address still works", r.status_code == 200, short(r))
    r = common.api_client("not-a-tmk-key").get(BASE + "/api/office/")
    P.check("API: a malformed key is limited too (429, not 401)", r.status_code == 429, short(r))
    r = requests.get(BASE + "/api/office/clients/", headers={"Authorization": "Bearer tmk_" + "y" * 5000})
    P.check("API: a 5,000-char key is refused cheaply", r.status_code in (401, 429), short(r))
    reset_windows()
    return P.done()


if __name__ == "__main__":
    sys.exit(main())
