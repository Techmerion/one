"""Shared plumbing for the probes in tools/probes/: the probe database, the running stack, sessions and results.

Everything here acts on the database probe_techmerion only (same cluster as tools/dev_postgres.py, provisioned
exactly like test_techmerion). Synthetic data only. Activation links, keys and cookies are kept in
.runtime/probes/world.json (git-ignored) and are never printed.
"""

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import requests

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ROOT = Path(__file__).resolve().parents[2]
RUNTIME = ROOT / ".runtime"
STATE = RUNTIME / "probes"
STATE.mkdir(parents=True, exist_ok=True)
WORLD_FILE = STATE / "world.json"
STACK_FILE = STATE / "stack.json"
RESULTS_FILE = STATE / "results.jsonl"
DB = "probe_techmerion"
APP_PORT = 8020
CLAM_PORT = 13310
ORIGIN = f"http://localhost:{APP_PORT}"  # the public origin
BASE = f"http://127.0.0.1:{APP_PORT}"  # Python clients: 127.0.0.1 avoids Windows' slow ::1 fallback
PY = (
    str(ROOT / ".venv" / "Scripts" / "python.exe")
    if (ROOT / ".venv" / "Scripts" / "python.exe").exists()
    else sys.executable
)
FORBIDDEN_DBS = {"test_techmerion", "e2e_techmerion"}


# ---------------------------------------------------------------- environment and database


def ahead(days) -> str:
    """A due date `days` after today in Athens: a probe that must succeed never runs past a fixed date."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    return (datetime.now(ZoneInfo("Europe/Athens")).date() + timedelta(days=days)).isoformat()


def pg_bin() -> Path:
    import pgserver

    return Path(pgserver.__file__).parent / "pginstall" / "bin"


def test_env() -> dict:
    path = RUNTIME / "test.env"
    if not path.exists():
        raise SystemExit("Start the local cluster first: python tools/dev_postgres.py start")
    return dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines() if "=" in line)


def chrome():
    """The browser the probes' pages run in: the Chromium Playwright downloaded or, on a computer without it, the
    Chromium browser TECHMERION_E2E_CHROME names (Brave), as the journeys take it (tests/e2e/conftest.py)."""
    named = os.getenv("TECHMERION_E2E_CHROME")
    if named:
        return named
    found = sorted((Path.home() / "AppData/Local/ms-playwright").glob("chromium-*/chrome-win64/chrome.exe"))
    return str(found[0]) if found else None


def env(role="app", **extra) -> dict:
    base = test_env()
    e = {
        **os.environ,
        **base,
        "PYTHONUTF8": "1",
        "TECHMERION_MODE": "test",
        "PGDATABASE": DB,
        "PGTESTDATABASE": DB,
        "PUBLIC_ORIGIN": ORIGIN,
        "CLAMAV_HOST": "127.0.0.1",
        "CLAMAV_PORT": str(CLAM_PORT),
        "ALLOWED_HOSTS": "localhost,127.0.0.1",
        "EMAIL_BACKEND": "tools.probes.slow_mail.Backend",
    }
    if role == "owner":
        e.update(PGUSER="techmerion_owner", PGPASSWORD=base["PGOWNER_PASSWORD"])
    elif role == "worker":
        e.update(PGUSER="techmerion_worker", PGPASSWORD=base["PGWORKER_PASSWORD"])
    else:
        e.update(PGUSER="techmerion_app", PGPASSWORD=base["PGPASSWORD"])
    e["PATH"] = str(pg_bin()) + os.pathsep + e.get("PATH", "")
    e.update(extra)
    assert e["PGDATABASE"] == DB and DB not in FORBIDDEN_DBS
    return e


def psql(sql, db=DB, check=True) -> str:
    """As the cluster's superuser (trust on 127.0.0.1), on the probe database unless told otherwise."""
    assert db not in FORBIDDEN_DBS, db
    base = test_env()
    out = subprocess.run(
        [
            str(pg_bin() / "psql"),
            "-v",
            "ON_ERROR_STOP=1",
            "-X",
            "-q",
            "-tA",
            "-h",
            "127.0.0.1",
            "-p",
            base["PGPORT"],
            "-U",
            "postgres",
            "-d",
            db,
            "-c",
            sql,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if check and out.returncode:
        raise RuntimeError(f"psql failed: {out.stderr.strip()[:500]}")
    return out.stdout.strip()


def provision():
    """Drop and recreate probe_techmerion like dev_postgres.py makes test_techmerion, migrate as the owner, grants."""
    psql(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)", "postgres")
    psql(f"CREATE DATABASE {DB} OWNER techmerion_owner", "postgres")
    for sql in [
        "REVOKE CREATE ON SCHEMA public FROM PUBLIC",
        "ALTER SCHEMA public OWNER TO techmerion_owner",
        "GRANT USAGE ON SCHEMA public TO techmerion_app",
        "ALTER DEFAULT PRIVILEGES FOR ROLE techmerion_owner IN SCHEMA public GRANT SELECT,INSERT,UPDATE,DELETE ON TABLES TO techmerion_app",
        "ALTER DEFAULT PRIVILEGES FOR ROLE techmerion_owner IN SCHEMA public GRANT USAGE,SELECT ON SEQUENCES TO techmerion_app",
    ]:
        psql(sql)
    e = env("owner")
    subprocess.run(
        [PY, "manage.py", "migrate", "--noinput"], env=e, cwd=ROOT, check=True, stdout=subprocess.DEVNULL
    )
    subprocess.run(
        [
            str(pg_bin() / "psql"),
            "-v",
            "ON_ERROR_STOP=1",
            "-q",
            "-h",
            "127.0.0.1",
            "-p",
            e["PGPORT"],
            "-d",
            DB,
            "-f",
            str(ROOT / "deploy" / "grants.sql"),
        ],
        env=e,
        check=True,
        stdout=subprocess.DEVNULL,
    )


def manage(*args, role="app", timeout=900, **extra):
    """A management command on the probe database; output captured (it may hold links: never print it)."""
    return subprocess.run(
        [PY, "manage.py", *args],
        env=env(role, **extra),
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
    )


def django_shell(code, role="app", timeout=600):
    """Run Python inside Django (settings of the probe database) and return its stdout."""
    out = subprocess.run(
        [
            PY,
            "-c",
            "import django,os;os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings');"
            "django.setup()\n" + code,
        ],
        env=env(role),
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
    )
    if out.returncode:
        raise RuntimeError("shell failed: " + out.stderr.strip()[-1500:])
    return out.stdout


# ---------------------------------------------------------------- the stack: fake clamd, web, workers


def _load_stack():
    return json.loads(STACK_FILE.read_text()) if STACK_FILE.exists() else {}


def _save_stack(data):
    STACK_FILE.write_text(json.dumps(data))


def _process_created(pid):
    """Creation timestamp of `pid` while still running, or None if gone (prevents killing a reused PID, X15)."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != 259:
                return None
            created, exited, kernel, user = (
                wintypes.FILETIME(),
                wintypes.FILETIME(),
                wintypes.FILETIME(),
                wintypes.FILETIME(),
            )
            if not kernel32.GetProcessTimes(
                handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel), ctypes.byref(user)
            ):
                return None
            return (created.dwHighDateTime << 32) | created.dwLowDateTime
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return None
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        parts = stat.read_text(encoding="ascii", errors="ignore").rsplit(")", 1)[-1].split()
        if len(parts) > 19:
            return int(parts[19])
    return 0


def _entry_pid(entry):
    if isinstance(entry, dict):
        return entry.get("pid")
    return entry


def _alive(entry):
    pid = _entry_pid(entry)
    if not pid:
        return False
    created = _process_created(pid)
    if created is None:
        return False
    if isinstance(entry, dict) and entry.get("created") is not None:
        return created == entry["created"]
    return True


def port_open(port, host="127.0.0.1"):
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def start_proc(name, argv, role="app", port=None, **extra):
    stack = _load_stack()
    if name in stack and _alive(stack[name]):
        return _entry_pid(stack[name])
    if port is not None and port_open(port):
        raise RuntimeError(
            f"Port {port} is already answering a process not owned by {STACK_FILE}; stop it before running probes."
        )
    log = open(STATE / f"{name}.log", "ab")
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    proc = subprocess.Popen(
        argv,
        env=env(role, **extra),
        cwd=ROOT,
        stdout=log,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        creationflags=flags,
    )
    stack[name] = {"pid": proc.pid, "created": _process_created(proc.pid)}
    _save_stack(stack)
    return proc.pid


def kill_proc(name, hard=True):
    stack = _load_stack()
    entry = stack.pop(name, None)
    _save_stack(stack)
    pid = _entry_pid(entry)
    if entry and _alive(entry):
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
        else:
            try:
                os.kill(int(pid), 9)
            except OSError:
                pass
        for _ in range(50):
            if not _alive(entry):
                break
            time.sleep(0.1)
    return pid


def start_clamd(delay_marker_seconds=20):
    start_proc(
        "clamd",
        [PY, str(Path(__file__).with_name("fake_clamd.py")), str(CLAM_PORT), str(delay_marker_seconds)],
        port=CLAM_PORT,
    )
    for _ in range(50):
        if port_open(CLAM_PORT):
            return
        time.sleep(0.1)
    raise RuntimeError("fake clamd did not start")


def start_web():
    start_proc(
        "web",
        [PY, str(Path(__file__).with_name("serve.py")), str(APP_PORT)],
        role="app",
        port=APP_PORT,
    )
    wait_web()


def wait_web(timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        try:
            if requests.get(BASE + "/health/", timeout=3).status_code < 500:
                return
        except requests.RequestException:
            pass
        time.sleep(0.3)
    raise RuntimeError("web did not answer /health/; see .runtime/probes/web.log")


def start_worker(queue):
    start_proc(
        f"worker-{queue}",
        [PY, "manage.py", "procrastinate", "worker", f"--queues={queue}", "--delete-jobs=successful"],
        role="worker",
    )
    time.sleep(1.5)


def start_stack():
    start_clamd()
    start_web()
    start_worker("files")
    start_worker("delivery")


def stop_stack():
    for name in list(_load_stack()):
        kill_proc(name)


def sweep(*business_ids, timeout=900):
    args = ["sweep"] + [x for b in business_ids for x in ("--business", str(b))]
    out = manage(*args, role="worker", timeout=timeout)
    return out


# ---------------------------------------------------------------- the world (ids, sessions, keys)


def load_world() -> dict:
    if not WORLD_FILE.exists():
        raise SystemExit("No world yet: python tools/probes/world.py")
    return json.loads(WORLD_FILE.read_text(encoding="utf-8"))


def save_world(world):
    WORLD_FILE.write_text(json.dumps(world, ensure_ascii=False, indent=1), encoding="utf-8")


class Client(requests.Session):
    """A signed-in device, from the cookies its browser context had after activation. POSTs carry CSRF and Origin
    like the app's own scripts."""

    def __init__(self, cookies=None, label=""):
        super().__init__()
        self.label = label
        self.headers.update({"Origin": BASE, "Accept": "application/json"})
        for c in cookies or []:
            self.cookies.set(c["name"], c["value"], path=c.get("path", "/"))

    @property
    def csrf(self):
        for c in self.cookies:
            if c.name == "csrftoken":
                return c.value
        return ""

    def request(self, method, url, *a, **kw):
        if url.startswith("/"):
            url = BASE + url
        kw.setdefault("timeout", 120)
        kw.setdefault("allow_redirects", False)
        if method.upper() not in {"GET", "HEAD"} and kw.pop("csrf", True):
            kw.setdefault("headers", {})
            kw["headers"].setdefault("X-CSRFToken", self.csrf)
        else:
            kw.pop("csrf", None)
        return super().request(method, url, *a, **kw)

    def post_json(self, url, data, **kw):
        return self.post(
            url,
            data=json.dumps(data, ensure_ascii=False).encode(),
            headers={"Content-Type": "application/json", **kw.pop("headers", {})},
            **kw,
        )


def client(world, who) -> Client:
    return Client(world["sessions"][who], who)


def api_client(key=None) -> requests.Session:
    s = requests.Session()
    if key:
        s.headers["Authorization"] = "Bearer " + key
    s.headers["Accept"] = "application/json"
    return s


# ---------------------------------------------------------------- results


class Probe:
    """Collects checks: each one passes or fails with a short reason (no secrets)."""

    def __init__(self, area):
        self.area = area
        self.rows = []

    def check(self, name, ok, detail=""):
        row = {"area": self.area, "check": name, "ok": bool(ok), "detail": str(detail)[:300]}
        self.rows.append(row)
        print(
            ("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail and not ok else ""), flush=True
        )
        with RESULTS_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return ok

    def info(self, name, detail):
        row = {"area": self.area, "check": name, "ok": None, "detail": str(detail)[:600]}
        self.rows.append(row)
        print("INFO " + name + ": " + str(detail), flush=True)
        with RESULTS_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    def done(self):
        failed = [r for r in self.rows if r["ok"] is False]
        print(f"== {self.area}: {sum(1 for r in self.rows if r['ok'])} passed, {len(failed)} failed")
        if os.environ.get("PROBE_DONE"):  # the runner's proof that the probe reached its end
            Path(os.environ["PROBE_DONE"]).write_text(self.area, encoding="utf-8")
        return 1 if failed else 0


def short(resp):
    try:
        body = resp.json()
        return f"{resp.status_code} {body.get('error', '')}"
    except Exception:
        return f"{resp.status_code} {resp.headers.get('Content-Type', '')}"


def pct(values, p):
    if not values:
        return float("nan")
    values = sorted(values)
    k = (len(values) - 1) * p / 100
    f = int(k)
    c = min(f + 1, len(values) - 1)
    return values[f] + (values[c] - values[f]) * (k - f)


def valid_afm(prefix8: str) -> str:
    total = sum(int(d) * 2 ** (8 - i) for i, d in enumerate(prefix8))
    return prefix8 + str(total % 11 % 10)


def rf_code(reference: str) -> str:
    """An ISO 11649 RF creditor reference with correct check digits."""
    moved = reference.upper() + "RF00"
    check = 98 - int("".join(str(int(ch, 36)) for ch in moved)) % 97
    return f"RF{check:02d}{reference.upper()}"


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "provision":
        provision()
        print("provisioned", DB)
    elif cmd == "start":
        start_stack()
        print("stack up on", BASE)
    elif cmd == "stop":
        stop_stack()
        print("stack stopped")
    else:
        print("usage: common.py provision|start|stop")
