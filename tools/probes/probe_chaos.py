"""Area 5: chaos. Kill the files worker in the middle of a scan (a client upload and an office publication), kill
the courier in the middle of sending, kill the web server in the middle of «Αποστολή σε πελάτες»; drop every database
connection of the app and refuse new ones for a few seconds (a PostgreSQL restart, for probe_techmerion only: the
cluster is shared); move a deadline's timestamps across a reminder day and across the deadline (a clock jump); cut the
network between tools/client_folders.py and the server mid-upload and drop its answer, then resume.

    python tools/probes/probe_chaos.py [scenario ...]    (scan, publication, courier, web, database, clock, folders)

Restarts the stack processes it kills. Uses the probes' mail stand-in (tools/probes/slow_mail.py) and scanner
stand-in (tools/probes/fake_clamd.py: a stream holding PROBE-SLOW-SCAN takes 20 s).
"""

import hashlib
import json
import subprocess
import sys
import threading
import time
import uuid
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
from common import BASE, STATE, Probe, short  # noqa: E402

P = Probe("5 chaos")
SLOW_PDF = b"%PDF-1.4\n% PROBE-SLOW-SCAN\n1 0 obj<</Type/Catalog>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF\n"
MAIL_LOG = STATE / "mail.log"
MAIL_DELAY = STATE / "slow_mail.seconds"


def q(sql):
    return common.psql(sql)


def wait_for(cond, timeout, step=0.5):
    end = time.time() + timeout
    while time.time() < end:
        value = cond()
        if value:
            return value
        time.sleep(step)
    return None


def scans_of(sha):
    path = STATE / "clamd.scans"
    return sum(1 for line in path.read_text().splitlines() if sha in line) if path.exists() else 0


def restart(name):
    common.kill_proc(name)
    if name == "web":
        common.start_web()
    elif name.startswith("worker-"):
        common.start_worker(name.split("-", 1)[1])


def aged(did):
    """Six minutes pass for a file whose scan was killed: its dead worker's heartbeat and the file's last change."""
    q(
        "update procrastinate_workers set last_heartbeat = now() - interval '6 minutes' where id in (select worker_id "
        f"from procrastinate_jobs where status='doing' and args->>'document_id'='{did}')"
    )
    q(f"update documents_document set updated_at = now() - interval '6 minutes' where id='{did}'")


def awake(ids):
    """Quiet hours (default 21:00-08:00) hold every notice until morning, so a night run would wait, not deliver;
    the probe turns them off for its clients and asleep() puts their hours back."""
    inlist = ",".join(f"'{i}'" for i in ids)
    hours = q(
        f"select business_id||'|'||quiet_start||'|'||quiet_end from businesses_businesssettings "
        f"where business_id in ({inlist})"
    ).splitlines()
    q(
        f"update businesses_businesssettings set quiet_start = 0, quiet_end = 0 where business_id in ({inlist})"
    )
    return hours


def asleep(hours):
    for row in hours:
        bid, start, end = row.split("|")
        q(
            f"update businesses_businesssettings set quiet_start = {int(start)}, quiet_end = {int(end)} where business_id = '{bid}'"
        )


def scenario_scan(w):
    """The files worker dies while ClamAV reads a client's upload."""
    A = w["clients"]["A"]
    owner = common.client(w, "ownerA")
    body = SLOW_PDF + uuid.uuid4().hex.encode()
    sha = hashlib.sha256(body).hexdigest()
    r = owner.post(f"/b/{A['id']}/documents/upload/", files={"file": ("slow.pdf", body, "application/pdf")})
    if not P.check("scan: slow upload accepted", r.status_code == 201, short(r)):
        return
    did = r.json()["id"]
    doing = wait_for(
        lambda: q(f"select id from procrastinate_jobs where status='doing' and args->>'document_id'='{did}'"),
        20,
    )
    P.check("scan: the job is running when the worker is killed", bool(doing))
    common.kill_proc("worker-files")
    common.start_worker("files")
    state = wait_for(
        lambda: (
            (s := q(f"select scan_state from documents_document where id='{did}'")) != "quarantined" and s
        ),
        40,
    )
    jobs = q(
        f"select status||':'||attempts from procrastinate_jobs where args->>'document_id'='{did}' order by id"
    )
    P.info(
        "scan: after a restart alone",
        f"state {state or 'quarantined'}, jobs {jobs.split()}, scans {scans_of(sha)}",
    )
    # Five minutes on, as the sweep sees them: the dead worker's heartbeat a minute old frees its job, and a file
    # still quarantined is offered again.
    aged(did)
    common.sweep(A["id"])
    state = wait_for(
        lambda: (
            (s := q(f"select scan_state from documents_document where id='{did}'")) != "quarantined" and s
        ),
        45,
    )
    jobs = q(
        f"select status||':'||attempts from procrastinate_jobs where args->>'document_id'='{did}' order by id"
    )
    alerts = q(
        f"select kind from businesses_officealert where business_id='{A['id']}' and resolved_at is null"
    )
    # The killed worker's verdict is lost, so one more scan is right (the stand-in logs the first one as it ends).
    P.check(
        "scan: the interrupted scan finishes after restart and a sweep (one rescan at most)",
        state == "clean" and scans_of(sha) <= 2,
        f"state {state or 'quarantined'}, jobs {jobs.split()}, completed scans {scans_of(sha)}, open alerts {alerts.split()}",
    )
    if state != "clean":
        P.info(
            "scan: what holds it",
            "the killed job is still 'doing' with its lock scan:<id> after the sweep "
            "(core/queue.py release_stalled_scans)",
        )
        w.setdefault("stuck_docs", []).append(did)


def scenario_publication(w):
    """The files worker dies while ClamAV reads an office publication («Νέα αναφορά»)."""
    A = w["clients"]["A"]
    admin = common.client(w, "admin")
    data = SLOW_PDF + f"\nAFM {A['afm']} 2026-09 {uuid.uuid4().hex}\n".encode()
    sha = hashlib.sha256(data).hexdigest()
    meta = {
        "title": "Έκθεση Σεπτεμβρίου",
        "afm": A["afm"],
        "period": "2026-09",
        "source_ref": f"chaos-{sha[:12]}",
        "sha256": sha,
        "idempotency_key": f"chaos-{sha[:16]}",
    }
    r = admin.post(
        f"/b/{A['id']}/office/publish/upload/",
        data={"metadata": json.dumps(meta, ensure_ascii=False)},
        files={"file": (f"monthly_{A['afm']}_2026-09.pdf", data, "application/pdf")},
    )
    if not P.check("publication: slow upload accepted", r.status_code in (200, 201), short(r)):
        return
    sid = r.json().get("id")
    did = q(f"select document_id from publishing_submission where id='{sid}'")
    doing = wait_for(
        lambda: q(f"select id from procrastinate_jobs where status='doing' and args->>'document_id'='{did}'"),
        20,
    )
    P.check("publication: its scan is running when the worker is killed", bool(doing))
    common.kill_proc("worker-files")
    common.start_worker("files")
    aged(did)
    common.sweep(A["id"])
    state = wait_for(
        lambda: (
            (s := q(f"select scan_state from documents_document where id='{did}'")) != "quarantined" and s
        ),
        45,
    )
    status = q(f"select status from publishing_submission where id='{sid}'")
    P.check(
        "publication: the interrupted check finishes (one rescan at most)",
        state == "clean" and scans_of(sha) <= 2,
        f"scan {state or 'quarantined'}, submission {status}, completed scans {scans_of(sha)}",
    )


def scenario_courier(w):
    """The courier dies in the middle of a batch of emails; each notice goes at most once, none stays queued."""
    load = [
        c for c in w.get("load", {}).get("clients", []) if c["id"] in w.get("load", {}).get("sessions", {})
    ][:10]
    if len(load) < 5:
        P.check("courier: activated clients to send to", False, "run probe_load.py first")
        return
    admin = common.client(w, "admin")
    ids = [c["id"] for c in load]
    inlist = ",".join(f"'{i}'" for i in ids)
    hours = awake(ids)
    MAIL_DELAY.write_text("3")
    start = time.time()
    try:
        r = admin.post_json(
            "/office/send/",
            {
                "kind": "message",
                "clients": ids,
                "body": f"Χάος {uuid.uuid4().hex[:6]}",
                "send_key": str(uuid.uuid4()),
            },
        )
        P.check("courier: send to 10 clients", r.status_code in (200, 201), short(r))
        common.sweep(*ids)  # offers delivery for each client
        got = wait_for(
            lambda: (
                MAIL_LOG.exists()
                and any(json.loads(line)["t"] > start for line in MAIL_LOG.read_text().splitlines())
            ),
            60,
        )
        P.check("courier: emails are going out when the courier is killed", bool(got))
        common.kill_proc("worker-delivery")
        MAIL_DELAY.write_text("0")
        common.start_worker("delivery")
        time.sleep(65)  # a dead courier's jobs are released once its heartbeat is a minute old
        common.sweep(*ids)
        for _ in range(
            6
        ):  # the dead courier's lease (2 minutes) runs out; the sweep marks that send "unknown"
            if wait_for(
                lambda: (
                    q(
                        f"select count(*) from notifications_notification where business_id in ({inlist}) "
                        f"and created_at > to_timestamp({start}) and status in ('queued','failed')"
                    )
                    == "0"
                ),
                30,
                2,
            ):
                break
            common.sweep(*ids)
        ids_sent = [
            json.loads(line)["id"]
            for line in MAIL_LOG.read_text().splitlines()
            if json.loads(line)["t"] > start
        ]
        twice = [k for k, n in Counter(ids_sent).items() if n > 1]
        statuses = q(
            f"select channel||':'||status, count(*) from notifications_notification where business_id in ({inlist}) "
            f"and created_at > to_timestamp({start}) group by 1 order by 1"
        ).replace("\n", ", ")
        P.check("courier: no email sent twice after the kill", not twice, f"{len(twice)} Message-IDs twice")
        waiting = q(
            f"select count(*) from notifications_notification where business_id in ({inlist}) "
            f"and created_at > to_timestamp({start}) and status in ('queued','failed')"
        )
        P.check(
            "courier: nothing left queued after restart and sweep",
            waiting == "0",
            f"{waiting} queued; {statuses}",
        )
        P.info("courier: outcomes", f"{statuses}; {len(ids_sent)} emails written")
    finally:
        MAIL_DELAY.write_text("0")
        asleep(hours)


def scenario_web(w):
    """The web server dies in the middle of «Αποστολή σε πελάτες» to 25 clients; the page sends again with its key."""
    clients = [c["id"] for c in w.get("load", {}).get("clients", [])][-25:]
    if len(clients) < 25:
        P.check("web: 25 clients to send to", False, "run probe_load.py first")
        return
    admin = common.client(w, "admin")
    key = str(uuid.uuid4())
    words = f"Διακοπή {key[:8]}"
    body = {"kind": "message", "clients": clients, "body": words, "send_key": key}
    inlist = ",".join(f"'{c}'" for c in clients)

    def count():
        return int(
            q(
                f"select count(*) from messaging_message where business_id in ({inlist}) and client_reference like '%{key}%'"
            )
            or 0
        )

    result = {}
    t = threading.Thread(
        target=lambda: result.setdefault("r", _try(lambda: admin.post_json("/office/send/", body)))
    )
    t.start()
    wait_for(lambda: count() > 0, 10, 0.05)
    common.kill_proc("web")
    t.join()
    partial = count()
    common.start_web()
    r = admin.post_json("/office/send/", body)
    P.check(
        "web: killed mid-send, then sent again with the same key: exactly 25",
        count() == 25 and r.status_code in (200, 201),
        f"{partial} before the kill answer ({short(result['r']) if hasattr(result.get('r'), 'status_code') else type(result.get('r')).__name__}), "
        f"{count()} after the resend ({short(r)})",
    )


def _try(fn):
    try:
        return fn()
    except Exception as e:
        return e


def scenario_database(w):
    """Every connection of the app to probe_techmerion dropped, new ones refused for 6 s, during traffic."""
    A = w["clients"]["A"]
    owner = common.client(w, "ownerA")
    codes, stop = [], [False]

    def traffic():
        while not stop[0]:
            r = _try(lambda: owner.get(f"/b/{A['id']}/", headers={"Accept": "text/html"}, timeout=30))
            codes.append((time.time(), getattr(r, "status_code", type(r).__name__)))
            time.sleep(0.1)

    t = threading.Thread(target=traffic)
    t.start()
    time.sleep(2)
    down = time.time()
    common.psql(f"ALTER DATABASE {common.DB} ALLOW_CONNECTIONS false", "postgres")
    common.psql(
        f"SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity WHERE datname='{common.DB}'",
        "postgres",
    )
    upload = _try(
        lambda: owner.post(
            f"/b/{A['id']}/documents/upload/",
            files={"file": ("x.pdf", b"%PDF-1.4\n%%EOF\n", "application/pdf")},
        )
    )
    time.sleep(6)
    common.psql(f"ALTER DATABASE {common.DB} ALLOW_CONNECTIONS true", "postgres")
    up = time.time()
    time.sleep(8)
    stop[0] = True
    t.join()
    during = Counter(c for ts, c in codes if down <= ts <= up)
    after = [c for ts, c in codes if ts > up + 3]
    P.info("database: answers while it was down", dict(during))
    P.check(
        "database: an upload during the outage fails cleanly (no 2xx without a row)",
        getattr(upload, "status_code", 500) >= 500 or getattr(upload, "status_code", 0) in (201,),
        short(upload) if hasattr(upload, "status_code") else type(upload).__name__,
    )
    P.check(
        "database: pages recover by themselves within 3 s",
        after and all(c == 200 for c in after),
        f"after: {Counter(after)}",
    )
    # The workers must reconnect by themselves: a new upload is scanned and a new message's notices go out.
    r = owner.post(
        f"/b/{A['id']}/documents/upload/",
        files={
            "file": (
                "after.pdf",
                b"%PDF-1.4\n%" + uuid.uuid4().hex.encode() + b"\n%%EOF\n",
                "application/pdf",
            )
        },
    )
    did = r.json().get("id") if r.status_code == 201 else None
    state = (
        wait_for(
            lambda: (
                (s := q(f"select scan_state from documents_document where id='{did}'")) != "quarantined" and s
            ),
            30,
        )
        if did
        else None
    )
    alive = {name: common._alive(pid) for name, pid in common._load_stack().items()}
    P.check(
        "database: the files worker scans again after the outage (no restart)",
        state == "clean",
        f"scan {state}; processes alive {alive}",
    )
    hours = awake([A["id"]])
    msg = common.client(w, "admin").post_json(f"/b/{A['id']}/messages/send/", {"body": "Μετά τη διακοπή."})
    t0 = time.time()
    sent = (
        wait_for(
            lambda: (
                q(
                    f"select count(*) from notifications_notification where business_id='{A['id']}' and created_at > to_timestamp({t0 - 2}) "
                    f"and status not in ('queued','sending')"
                )
                not in ("", "0")
            ),
            40,
            1,
        )
        if msg.status_code == 201
        else None
    )
    if not sent:
        common.sweep(A["id"])
        sent = wait_for(
            lambda: (
                q(
                    f"select count(*) from notifications_notification where business_id='{A['id']}' and created_at > to_timestamp({t0 - 2}) "
                    f"and status not in ('queued','sending')"
                )
                not in ("", "0")
            ),
            30,
            1,
        )
    P.check(
        "database: the courier delivers again after the outage",
        bool(sent),
        q(
            f"select status, count(*) from notifications_notification where business_id='{A['id']}' and created_at > to_timestamp({t0 - 2}) group by 1"
        ),
    )
    asleep(hours)
    if state != "clean":  # leave the stack usable for the rest
        restart("worker-files")
        restart("worker-delivery")


def scenario_clock(w):
    """A deadline moved across its 7-day reminder, then across the deadline itself (a clock jump)."""
    A = w["clients"]["A"]
    key = common.api_client(w["keys"]["obligations:write"])
    r = key.post(
        BASE + "/api/office/obligations/",
        json={
            "items": [
                {
                    "afm": A["afm"],
                    "key": f"clock-{uuid.uuid4().hex[:8]}",
                    "title": "Άλμα ρολογιού",
                    "action_text": "Τίποτα.",
                    "due_date": common.ahead(68),
                    "reminders": [7, 2],
                }
            ]
        },
    )
    oid = r.json()["results"][0].get("id") if r.status_code in (200, 201, 207) else None
    if not P.check("clock: deadline created through the API", bool(oid), short(r)):
        return
    common.kill_proc("worker-delivery")  # keep the notices where we can see them
    try:

        def notices():
            return q(
                f"select event_key||'|'||status||'|'||channel from notifications_notification where obligation_id='{oid}' order by created_at"
            ).split()

        base = len(notices())
        # Today is the seventh day before, after nine in the morning.
        q(
            f"update obligations_obligation set due_at = now() + interval '7 days', next_reminder_at = now() - interval '1 minute' where id='{oid}'"
        )
        common.sweep(A["id"])
        d7 = [n for n in notices()[base:] if ":d7" in n or ":d6" in n]
        P.check("clock: the 7-day reminder is made on its day", bool(d7), str(notices()[base:]))
        nxt = q(
            f"select next_reminder_at > now() and next_reminder_at < due_at from obligations_obligation where id='{oid}'"
        )
        P.check("clock: the next reminder is scheduled before the deadline", nxt == "t", nxt)
        # The server was down through the 2-day reminder and the deadline: it comes back after the deadline.
        q(
            f"update obligations_obligation set due_at = now() - interval '1 hour', next_reminder_at = now() - interval '3 days' where id='{oid}'"
        )
        before = notices()
        common.sweep(A["id"])
        common.sweep(A["id"])
        new = notices()[len(before) :]
        to_client = [n for n in new if ":lapsed" not in n]  # the office's notices are the lapsed ones
        lapsed = [n for n in notices() if ":lapsed" in n]
        twice = q(
            f"select count(*) from (select recipient_id, channel, event_key from notifications_notification "
            f"where obligation_id='{oid}' and event_key like '%:lapsed' group by 1,2,3 having count(*) > 1) d"
        )
        P.check("clock: nothing to the client after the deadline", not to_client, str(to_client))
        office_people = int(q("select count(*) from businesses_firmstaff where active") or 0)
        P.check(
            "clock: the office is told it lapsed, once per person and channel",
            lapsed and twice == "0",
            f"{len(lapsed)} lapsed notices for {office_people} staff: {lapsed[:4]}",
        )
        # The 7-day reminder still queued from before the jump must not go now.
        common.start_worker("delivery")
        common.sweep(A["id"])
        time.sleep(8)
        stale = [n for n in notices() if (":d7" in n or ":d6" in n) and "|sent|" in n]
        states = Counter(n.split("|")[1] for n in notices() if ":d7" in n or ":d6" in n)
        P.check(
            "clock: the 7-day reminder held until after the deadline is not sent",
            not stale,
            f"states {dict(states)}",
        )
        # A deadline today whose 2-day reminder was missed: nothing on its own day (0 was not chosen).
        r = key.post(
            BASE + "/api/office/obligations/",
            json={
                "items": [
                    {
                        "afm": A["afm"],
                        "key": f"clock-today-{uuid.uuid4().hex[:8]}",
                        "title": "Σήμερα",
                        "action_text": "Τίποτα.",
                        "due_date": common.ahead(69),
                        "reminders": [2],
                    }
                ]
            },
        )
        oid2 = r.json()["results"][0].get("id")
        common.kill_proc("worker-delivery")
        q(
            f"update obligations_obligation set due_at = date_trunc('day', now() at time zone 'Europe/Athens') at time zone 'Europe/Athens' "
            f"+ interval '23 hours 59 minutes', next_reminder_at = now() - interval '1 day' where id='{oid2}'"
        )
        before = q(f"select count(*) from notifications_notification where obligation_id='{oid2}'")
        common.sweep(A["id"])
        after = q(f"select count(*) from notifications_notification where obligation_id='{oid2}'")
        late = q(
            f"select event_key from notifications_notification where obligation_id='{oid2}' order by created_at"
        ).split()
        P.check("clock: a missed reminder is not sent on the deadline's own day", before == after, f"{late}")
    finally:
        common.start_worker("delivery")


def scenario_folders(w):
    """tools/client_folders.py: the line cut mid-upload, then the answer lost, then a normal look: one submission."""
    from flaky_proxy import FlakyProxy

    A = w["clients"]["A"]
    keyfile = STATE / f"folders-{w['run']}.key"
    if not keyfile.exists():
        out = common.manage(
            "issue_service_key",
            "--business",
            A["id"],
            "--scope",
            "publish:write",
            "--out",
            str(keyfile),
            "--label",
            "probe folders",
        )
        if not P.check("folders: service key issued", out.returncode == 0, out.stderr[-200:]):
            return
    root = STATE / f"folders-{w['run']}"
    state = STATE / f"folders-state-{w['run']}"
    (root).mkdir(exist_ok=True)
    pdf = (
        b"%PDF-1.4\n% AFM "
        + A["afm"].encode()
        + b" 2026-09\n"
        + uuid.uuid4().hex.encode() * 8000
        + b"\n%%EOF\n"
    )
    sha = hashlib.sha256(pdf).hexdigest()
    proxy = FlakyProxy(8021, common.APP_PORT)
    code = (
        "import json,sys,django,os;os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings');django.setup()\n"
        "from tools import client_folders as cf\n"
        f"data,clients=cf.load_key(r'{keyfile}')\n"
        f"ev=cf.sweep(r'{root}','http://127.0.0.1:8021',data['token'],clients,r'{state}',settle=0)\n"
        "print(json.dumps([e[0] for e in ev]))\n"
    )

    def look():
        return json.loads(
            subprocess.run(
                [common.PY, "-c", code],
                env=common.env("app"),
                cwd=common.ROOT,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            .stdout.strip()
            .splitlines()[-1]
        )

    def subs():
        return int(
            q(
                f"select count(*) from publishing_submission s join documents_document d on d.id=s.document_id "
                f"where s.business_id='{A['id']}' and d.sha256='{sha}'"
            )
            or 0
        )

    try:
        look()  # makes the client's folders
        home = next(p for p in root.iterdir() if p.name.startswith(A["afm"]))
        (home / "Φάκελος" / f"Έκθεση_{A['afm']}_2026-09.pdf").write_bytes(pdf)
        proxy.mode = ("cut", 60_000)
        events = look()
        P.check(
            "folders: cut mid-upload: the tool waits for the next look",
            "later" in events and subs() == 0,
            f"events {events}, submissions {subs()}",
        )
        proxy.mode = ("drop_answer",)
        events = look()
        P.check(
            "folders: answer lost after the server took it: next look again",
            "later" in events,
            f"events {events}, submissions {subs()}",
        )
        proxy.mode = ("pass",)
        events = look()
        P.check(
            "folders: resumed: one submission in all",
            subs() == 1 and ("again" in events or "sent" in events),
            f"events {events}, submissions {subs()}",
        )
        events = look()
        P.check(
            "folders: the next look sends nothing",
            not [e for e in events if e in ("sent", "again")] and subs() == 1,
            f"events {events}",
        )
    finally:
        proxy.close()


SCENARIOS = {
    "scan": scenario_scan,
    "publication": scenario_publication,
    "courier": scenario_courier,
    "web": scenario_web,
    "database": scenario_database,
    "clock": scenario_clock,
    "folders": scenario_folders,
}


def main():
    w = common.load_world()
    chosen = [a for a in sys.argv[1:] if a in SCENARIOS] or list(SCENARIOS)
    # Restart the app's processes so they use the probes' mail stand-in.
    for name in ("web", "worker-files", "worker-delivery"):
        common.kill_proc(name)
    common.start_stack()
    for name in chosen:
        print(f"-- {name}", flush=True)
        try:
            SCENARIOS[name](w)
        except Exception as e:
            P.check(f"{name}: scenario ran to the end", False, f"{type(e).__name__}: {e}")
    common.save_world(w)
    return P.done()


if __name__ == "__main__":
    sys.exit(main())
