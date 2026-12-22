"""Area 4: load. 500 synthetic clients for one office (made through «Νέος πελάτης», as the office would), 50 of
them activated by their owners. Times: making a client, the office start page cold and warm, the API's client list,
a send to 25 clients, an API batch of 25, giving a new member of staff every client, a sweep pass, a client's first
page; then 50 client sessions hitting their first page together for 60 s (p50/p95, errors). Measured
before with 1,000 clients: start page 0.27 s once counted, a message to 25 clients 1.1 s, staff given every client
30 s, a sweep pass 26 s.

    python tools/probes/probe_load.py [clients=500] [sessions=50] [seconds=60]

The web server here is Django's threaded one in one process (tools/probes/serve.py), not two gunicorn workers.
"""

import asyncio
import statistics
import sys
import threading
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
from common import BASE, Probe, pct, short, valid_afm  # noqa: E402

P = Probe("4 load")
N = int(sys.argv[1]) if len(sys.argv) > 1 else 500
SESSIONS = int(sys.argv[2]) if len(sys.argv) > 2 else 50
SECONDS = int(sys.argv[3]) if len(sys.argv) > 3 else 60


def timed(fn):
    t = time.perf_counter()
    r = fn()
    return r, time.perf_counter() - t


def stats(xs):
    if not xs:  # every request failed: the checks that read the numbers fail, the run goes on
        return "n=0"
    return f"n={len(xs)} p50={pct(xs, 50) * 1000:.0f} ms p95={pct(xs, 95) * 1000:.0f} ms max={max(xs) * 1000:.0f} ms"


PIN = "408263"  # every synthetic device's PIN; not one the app refuses as obvious, as 135790 came to be


async def activate_many(links, parallel=5):
    from playwright.async_api import async_playwright

    chrome = common.chrome()
    out = {}
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            executable_path=chrome,
            args=["--host-resolver-rules=MAP localhost 127.0.0.1"],
        )
        gate = asyncio.Semaphore(parallel)

        async def one(bid, link):
            async with gate:
                ctx = await browser.new_context(locale="el-GR")
                page = await ctx.new_page()
                # Every owner here comes from 127.0.0.1, and activation allows 20 per address per 15 minutes
                # (apps/accounts/services.py:118): the window is reset so each counts as its own phone.
                common.psql("update accounts_ratebucket set reset_at = now() - interval '1 second'")
                # An activation an earlier interrupted run started in another browser blocks the link for ten minutes.
                invitation = link.split("/activate/", 1)[1].split("/", 1)[0]
                common.psql(
                    f"update accounts_activation set expires_at = now() where invitation_id = '{invitation}' "
                    "and consumed_at is null and expires_at > now()"
                )
                try:
                    await page.goto(link)
                    await page.locator("#activation-form button").click()
                    await page.locator("#pin-form").wait_for(timeout=60_000)  # a new device: its PIN, twice
                    await page.locator("#pin-form [name=pin]").fill(PIN)
                    await page.locator("#pin-form [name=repeat]").fill(PIN)
                    await page.locator("#pin-form button").click()
                    await page.wait_for_url(lambda url: "/activate/" not in url, timeout=60_000)
                    out[bid] = await ctx.cookies()
                except Exception as e:
                    out[bid] = None
                    print("activation failed", type(e).__name__, flush=True)
                await ctx.close()

        await asyncio.gather(*(one(b, link) for b, link in links.items()))
        await browser.close()
    return out


def main():
    w = common.load_world()
    admin = common.client(w, "admin")
    load = w.setdefault("load", {"clients": [], "links": {}, "sessions": {}})
    have = len(w["clients"]) + len(w.get("race_clients", [])) + len(load["clients"])
    made_times = []
    while have < N:
        i = len(load["clients"])
        afm = valid_afm(f"6{i:03d}{w['run'] % 10000:04d}")
        r, t = timed(
            lambda: admin.post_json(
                "/office/clients/",
                {
                    "name": f"SYNTHETIC Φορτίο {i:03d}",
                    "afm": afm,
                    "owner_email": f"load{i}.{w['run']}@probe.example.test",
                    "kads": "56.10",
                },
            )
        )
        if r.status_code != 201:
            P.check("make a synthetic client", False, short(r))
            break
        made_times.append(t)
        load["clients"].append({"id": r.json()["business_id"], "afm": afm})
        if len(load["links"]) < SESSIONS:
            load["links"][r.json()["business_id"]] = r.json()["activation_url"]
        have += 1
        if len(made_times) % 50 == 0:
            common.save_world(w)
            print(f"  {have} clients ({stats(made_times[-50:])})", flush=True)
    common.save_world(w)
    if made_times:
        P.info(
            "making a client («Νέος πελάτης»)",
            stats(made_times) + f"; the last 50: p50 {pct(made_times[-50:], 50) * 1000:.0f} ms",
        )
        P.check(
            "making a client stays under 5 s at 500 clients",
            pct(made_times[-50:], 95) < 5,
            stats(made_times[-50:]),
        )
    total = int(common.psql("select count(*) from businesses_business where active"))
    # The office's own firm: its clients and its own space (the second firm's clients are not its own).
    firm = common.psql(f"select firm_id from businesses_business where id = '{w['clients']['A']['id']}'")
    in_firm = int(
        common.psql(f"select count(*) from businesses_business where active and firm_id = '{firm}'")
    )
    P.info("clients in the office", total)

    # 50 owners activate their phones (virtual authenticators), then each client gets numbers and a deadline.
    todo = {b: link for b, link in load["links"].items() if b not in load["sessions"]}
    for bid, link in list(todo.items()):
        # A link an interrupted run already spent: the office issues the owner a device link instead.
        invitation = link.split("/activate/", 1)[1].split("/", 1)[0]
        person = common.psql(
            f"select person_id from accounts_invitation where id='{invitation}' and used_at is not null"
        )
        if person:
            r = admin.post_json(f"/b/{bid}/people/extra-device/", {"person_id": person})
            if r.status_code in (200, 201):
                todo[bid] = load["links"][bid] = r.json()["activation_url"]
    if todo:
        t = time.perf_counter()
        got = asyncio.run(activate_many(todo))
        load["sessions"].update({b: c for b, c in got.items() if c})
        P.info(
            "activations",
            f"{sum(1 for c in got.values() if c)} of {len(todo)} in {time.perf_counter() - t:.0f} s",
        )
        common.save_world(w)
    key = common.api_client(w["keys"]["all"])
    batch = [c for c in load["clients"] if c["id"] in load["sessions"]][:25]
    r, t = timed(
        lambda: key.post(
            BASE + "/api/office/figures/",
            json={
                "items": [
                    {
                        "afm": c["afm"],
                        "months": [
                            {"month": m, "income": "1000", "expenses": "600"}
                            for m in ("2026-07", "2026-08", "2026-09")
                        ],
                    }
                    for c in batch
                ]
            },
        )
    )
    # 25 clients each done, not a fast refusal that passed the timing.
    P.check("25 activated clients for the API batches", len(batch) == 25, f"{len(batch)} activated")
    P.check(
        f"API: figures for 25 clients in one call ({t:.2f} s, under 60 s)",
        done(r, batch) and t < 60,
        short(r),
    )
    r, t = timed(
        lambda: key.post(
            BASE + "/api/office/obligations/",
            json={
                "items": [
                    {
                        "afm": c["afm"],
                        "key": f"load-{c['afm']}-{w['run']}",
                        "title": "ΦΠΑ Οκτωβρίου",
                        "action_text": "Τιμολόγια.",
                        "due_date": common.ahead(35),
                    }
                    for c in batch
                ]
            },
        )
    )
    P.check(f"API: deadlines for 25 clients in one call ({t:.2f} s)", done(r, batch) and t < 60, short(r))

    # The office start page: as it is, cold (digest dropped, as after a deploy before the sweep), warm.
    def page():
        return admin.get("/office/", headers={"Accept": "text/html"}, timeout=300)

    r, t_now = timed(page)
    P.info("start page as it is", f"{t_now:.2f} s ({r.status_code}, {len(r.content) // 1024} KiB)")
    common.psql("delete from businesses_officedigest")
    r, t_cold = timed(page)
    P.check(
        f"start page cold at {total} clients under the 60 s worker limit ({t_cold:.1f} s)",
        r.status_code == 200 and t_cold < 60,
        short(r),
    )
    warm = [timed(page) for _ in range(5)]
    P.check(
        f"start page warm ({statistics.median(t for _r, t in warm):.2f} s; logic says 0.27 s at 1,000)",
        all(r.status_code == 200 for r, _t in warm) and statistics.median(t for _r, t in warm) < 2,
        stats([t for _r, t in warm]),
    )
    r, t = timed(lambda: key.get(BASE + "/api/office/clients/", timeout=300))
    listed = len(r.json().get("clients", [])) if r.ok else 0
    # Every client of the firm, the office's own space aside (core/office_api.py handled).
    P.check(
        f"API client list: every client ({t:.2f} s)",
        r.status_code == 200 and listed == in_firm - 1,
        f"{listed} of {in_firm - 1}, {short(r)}",
    )
    clerk = common.client(w, "clerk")
    r, t = timed(lambda: clerk.get("/office/", headers={"Accept": "text/html"}, timeout=300))
    # It must open; its time stays informational.
    P.check(f"clerk's start page opens ({t:.1f} s)", r.status_code == 200, short(r))

    # A message to 25 clients, as «Αποστολή σε πελάτες» sends one group.
    targets = [c["id"] for c in load["clients"][-25:]]

    def sent(r):
        return r.status_code in (200, 201) and r.json().get("sent") == len(targets) == 25

    r, t = timed(
        lambda: admin.post_json(
            "/office/send/",
            {
                "kind": "message",
                "clients": targets,
                "body": "Υπενθύμιση φορτίου.",
                "send_key": str(uuid.uuid4()),
            },
        )
    )
    P.check(f"send to 25 clients ({t:.2f} s; logic says 1.1 s)", sent(r) and t < 10, short(r))
    r, t = timed(
        lambda: admin.post_json(
            "/office/send/",
            {
                "kind": "deadline",
                "clients": targets,
                "title": "Μισθοδοσία",
                "action_text": "Στείλτε τις ώρες.",
                "due_date": common.ahead(38),
                "send_key": str(uuid.uuid4()),
            },
        )
    )
    P.check(f"deadline to 25 clients ({t:.2f} s)", sent(r) and t < 10, short(r))

    # A new member of staff gets every client (one transaction under the firm lock).
    email = f"newstaff.{uuid.uuid4().hex[:6]}@probe.example.test"
    r, t = timed(lambda: admin.post_json("/office/staff/", {"email": email, "role": "staff"}, timeout=300))
    given = int(
        common.psql(
            "select count(*) from businesses_membership m join accounts_person p on p.id = m.person_id "
            f"where p.email = '{email}' and m.active"
        )
        or 0
    )
    P.check(
        f"new member of staff given {total} clients ({t:.1f} s, under 60 s; logic says 30 s at 1,000)",
        r.status_code == 201 and given == in_firm and t < 60,
        f"{short(r)}, {given} of {in_firm}",
    )

    # A sweep pass over every client.
    out, t = timed(lambda: common.sweep(timeout=1800))
    P.check(
        f"sweep pass over {total} clients ({t:.0f} s; logic says 26 s at 1,000)",
        out.returncode == 0,
        out.stderr[-200:],
    )
    failures = out.stderr.count("failed")
    P.check("sweep pass without per-client failures", failures == 0, out.stderr.strip()[-300:])

    # A client's first page, alone and with 50 sessions at once.
    sessions = [common.Client(c, bid) for bid, c in list(load["sessions"].items())[:SESSIONS]]
    if len(sessions) < SESSIONS:  # one session passed for fifty
        P.check(f"{SESSIONS} client sessions for the load", False, f"{len(sessions)} activated owners")
        return P.done()
    one = [
        timed(lambda: sessions[0].get(f"/b/{sessions[0].label}/", headers={"Accept": "text/html"}))[1]
        for _ in range(20)
    ]
    P.info("client first page, alone", stats(one))
    times, errors, lock = [], {}, threading.Lock()
    stop = time.time() + SECONDS

    def worker(c):
        while time.time() < stop:
            t = time.perf_counter()
            try:
                r = c.get(f"/b/{c.label}/", headers={"Accept": "text/html"}, timeout=60)
                code = r.status_code
            except Exception as e:
                code = type(e).__name__
            dt = time.perf_counter() - t
            with lock:
                if code == 200:
                    times.append(dt)
                else:
                    errors[code] = errors.get(code, 0) + 1

    threads = [threading.Thread(target=worker, args=(c,)) for c in sessions]
    [th.start() for th in threads]
    [th.join() for th in threads]
    P.info(
        f"{len(sessions)} sessions x {SECONDS} s on their first page",
        stats(times) + f", {len(times) / SECONDS:.1f} req/s, errors {errors}",
    )
    P.check(f"{len(sessions)} concurrent sessions: no errors", not errors, str(errors))
    P.check(
        f"{len(sessions)} concurrent sessions: p95 under 5 s (one dev-server process; noisy on a shared machine)",
        pct(times, 95) < 5,
        stats(times),
    )
    return P.done()


def done(r, items):
    """Every item of an office API batch done (200, `done` the count asked)."""
    try:
        return r.status_code == 200 and r.json().get("done") == len(items)
    except ValueError:
        return False


if __name__ == "__main__":
    sys.exit(main())
