"""The live stack the end-to-end journeys run against.

Its own database, e2e_techmerion, in the local PostgreSQL cluster of tools/dev_postgres.py, provisioned the way that
tool provisions test_techmerion (owner techmerion_owner, runtime role techmerion_app, worker role techmerion_worker,
the same schema grants), migrated as the owner and then restricted by deploy/grants.sql. On it, as production runs
them (deploy/compose.production.yml): the web server (runserver here, gunicorn there), the files worker and the
courier as the runtime role, and the sweep on demand as the worker role. ClamAV is a stand-in on a
local port that speaks clamd's INSTREAM protocol and gives the same verdicts as the rule tests' stand-in
(tests/conftest.py). Mail goes to files in the run's directory, where the journeys read activation links.

Never touches test_techmerion. Never prints links, keys or cookies: the logs of the run stay in .runtime/e2e/<run>.
"""

import email
import email.policy
import os
import re
import shutil
import socketserver
import struct
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DB = "e2e_techmerion"
PORT = 8010
ORIGIN = f"http://localhost:{PORT}"
PYTHON = sys.executable
MALWARE_MARKER = b"SYNTHETIC-MALWARE-SIGNATURE-FOR-TESTS"


def _external_pg() -> bool:
    """In CI, PostgreSQL and psql are provided by the runner service (no pgserver wheel installed)."""
    return os.getenv("TECHMERION_E2E_EXTERNAL_PG") == "1"


def _dev_pg():
    from tools import dev_postgres

    return dev_postgres


def _pg_host() -> str:
    return os.getenv("PGHOST", "127.0.0.1") if _external_pg() else "127.0.0.1"


def _pg_port() -> str:
    return str(os.getenv("PGPORT", "5432")) if _external_pg() else str(_dev_pg().PORT)


def _psql_bin() -> str:
    if _external_pg():
        return shutil.which("psql") or "psql"
    return str(_dev_pg().bin_dir() / "psql")


def _pg_base_env() -> dict:
    if _external_pg():
        required = (
            "PGPASSWORD",
            "PGOWNER_PASSWORD",
            "PGWORKER_PASSWORD",
            "DJANGO_SECRET_KEY",
            "DATA_CURRENT_KEY",
            "DATA_KEYS_JSON",
        )
        missing = [k for k in required if not os.getenv(k)]
        if missing:
            raise RuntimeError("TECHMERION_E2E_EXTERNAL_PG=1 requires env vars: " + ", ".join(missing))
        return {k: os.environ[k] for k in required}
    return _dev_pg().load_env()


class _Clamd(socketserver.BaseRequestHandler):
    """clamd's INSTREAM, PING and VERSION, as apps.documents.clamav speaks them."""

    def _line(self):
        out = b""
        while True:
            ch = self.request.recv(1)
            if not ch or ch in b"\n\0":
                return out
            out += ch

    def _exact(self, size):
        data = b""
        while len(data) < size:
            chunk = self.request.recv(size - len(data))
            if not chunk:
                raise ConnectionError("short read")
            data += chunk
        return data

    def handle(self):
        command = self._line().decode(errors="replace").lstrip("nz")
        if command == "PING":
            self.request.sendall(b"PONG\n")
        elif command == "VERSION":
            self.request.sendall(b"ClamAV 1.4.0/27000/Mon Oct 19 09:00:00 2026\n")
        elif command == "INSTREAM":
            data = b""
            while True:
                size = struct.unpack("!L", self._exact(4))[0]
                if not size:
                    break
                data += self._exact(size)
            self.server.scanned += 1
            verdict = b"Synthetic.Test.Signature FOUND" if MALWARE_MARKER in data else b"OK"
            self.request.sendall(b"stream: " + verdict + b"\n")


class ClamdStandIn(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Clamd)
        self.scanned = 0
        self.thread = threading.Thread(target=self.serve_forever, daemon=True)
        self.thread.start()

    @property
    def port(self):
        return self.server_address[1]


class Stack:
    def __init__(self, run_dir: Path):
        self.dir = run_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "mail").mkdir(exist_ok=True)
        self.clamd = None
        self.processes = {}

    # -- environment -------------------------------------------------------------------------------------------
    def env(self, role="app"):
        base = _pg_base_env()
        env = {**os.environ, **base}
        env.update(
            {
                "TECHMERION_MODE": "test",
                "PGDATABASE": DB,
                "PGTESTDATABASE": DB,
                "PGHOST": _pg_host(),
                "PGPORT": _pg_port(),
                "PGUSER": "techmerion_app",
                "PGPASSWORD": base["PGPASSWORD"],
                "PUBLIC_ORIGIN": ORIGIN,
                "ALLOWED_HOSTS": "localhost,127.0.0.1",
                "DJANGO_SETTINGS_MODULE": "tests.e2e.settings",
                "TECHMERION_E2E_DIR": str(self.dir),
                "CLAMAV_HOST": "127.0.0.1",
                "CLAMAV_PORT": str(self.clamd.port if self.clamd else 3310),
                # As behind the production edge: the browser contexts (one device each) carry their own address in
                # X-Real-IP, so per-address limits count per device as they would for real people.
                "TRUSTED_PROXY_NETWORKS": "127.0.0.1/32",
                "RELAY_PURGE": "false",
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
            }
        )
        if role == "owner":
            env.update(PGUSER="techmerion_owner", PGPASSWORD=base["PGOWNER_PASSWORD"])
        elif role == "worker":
            env.update(PGUSER="techmerion_worker", PGPASSWORD=base["PGWORKER_PASSWORD"])
        if not _external_pg():
            env["PATH"] = str(_dev_pg().bin_dir()) + os.pathsep + env.get("PATH", "")
        return env

    def psql(self, sql, db=DB):
        """As the cluster's superuser (local trust): provisioning, and the journeys' clock moves and checks."""
        # The statement goes in on stdin as UTF-8: Windows hands command-line arguments over in its ANSI code page.
        result = subprocess.run(
            [
                _psql_bin(),
                "-v",
                "ON_ERROR_STOP=1",
                "-h",
                _pg_host(),
                "-p",
                _pg_port(),
                "-U",
                "postgres",
                "-d",
                db,
                "-tA",
                "-q",
                "-F",
                "\t",
            ],
            input=sql,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env={**os.environ, "PGCLIENTENCODING": "UTF8"},
        )
        if result.returncode:
            raise RuntimeError(f"psql failed: {result.stderr.strip()[:500]}")
        return result.stdout.strip()

    def rows(self, sql):
        out = self.psql(sql)
        return [line.split("\t") for line in out.splitlines() if line]

    def manage(self, *args, role="app", timeout=600, check=True):
        result = subprocess.run(
            [PYTHON, str(ROOT / "manage.py"), *args],
            env=self.env(role),
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
        )
        if check and result.returncode:
            raise RuntimeError(
                f"manage.py {args[0]} failed ({result.returncode}): {result.stderr.strip()[-1500:]}"
            )
        return result

    # -- life cycle --------------------------------------------------------------------------------------------
    def provision(self):
        if not _external_pg():
            _dev_pg().start()  # idempotent: the cluster, its roles and test_techmerion as the coordinator's tool makes them
        self.psql(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)", db="postgres")
        self.psql(f"CREATE DATABASE {DB} OWNER techmerion_owner", db="postgres")
        for sql in [
            "REVOKE CREATE ON SCHEMA public FROM PUBLIC",
            "ALTER SCHEMA public OWNER TO techmerion_owner",
            "GRANT USAGE ON SCHEMA public TO techmerion_app",
            "ALTER DEFAULT PRIVILEGES FOR ROLE techmerion_owner IN SCHEMA public "
            "GRANT SELECT,INSERT,UPDATE,DELETE ON TABLES TO techmerion_app",
            "ALTER DEFAULT PRIVILEGES FOR ROLE techmerion_owner IN SCHEMA public "
            "GRANT USAGE,SELECT ON SEQUENCES TO techmerion_app",
        ]:
            self.psql(sql)

    def migrate(self):
        self.manage("migrate", "--noinput", role="owner")
        env = self.env("owner")
        subprocess.run(
            [
                _psql_bin(),
                "-v",
                "ON_ERROR_STOP=1",
                "-q",
                "-h",
                _pg_host(),
                "-p",
                _pg_port(),
                "-d",
                DB,
                "-f",
                str(ROOT / "deploy" / "grants.sql"),
            ],
            env=env,
            check=True,
            capture_output=True,
        )

    def _spawn(self, name, args, role="app"):
        log = open(self.dir / f"{name}.log", "ab")
        self.processes[name] = (
            subprocess.Popen(
                [PYTHON, *args],
                env=self.env(role),
                cwd=ROOT,
                stdout=log,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
            ),
            log,
        )

    def start(self):
        # One run at a time on this port and this database. provision() below drops the database under a run that is
        # still going, and Windows lets a second web server listen on the same port, so either run's pages were then
        # answered by either server. Refused before anything is
        # touched.
        try:
            with urllib.request.urlopen(ORIGIN + "/health/", timeout=3):
                answered = True
        except urllib.error.HTTPError:
            answered = True
        except Exception:
            answered = False
        if answered:
            raise RuntimeError(
                f"{ORIGIN} already answers: another journey run, or a web server left from one, holds port {PORT}. "
                "Wait for it or stop it. Nothing was started and the database was not touched."
            )
        self.clamd = ClamdStandIn()
        self.provision()
        self.migrate()
        self.manage("collectstatic", "--noinput")
        # Production starts every process with check_security; here its verdict is kept with the run's logs (the
        # shared checkout may be mid-change) and the journeys go on, so the report can name it.
        checked = self.manage("check_security", check=False)
        self.security_check = f"exit {checked.returncode}: {(checked.stdout + checked.stderr).strip()[-400:]}"
        (self.dir / "check_security.txt").write_text(self.security_check, encoding="utf-8")
        if os.getenv("TECHMERION_RELEASE") == "1" and checked.returncode:
            # A release candidate runs only as production would start it.
            raise RuntimeError("check_security failed: " + self.security_check)
        self._spawn("web", [str(ROOT / "tests" / "e2e" / "web.py"), str(PORT)])
        self._spawn("files-worker", [str(ROOT / "tests" / "e2e" / "worker.py"), "files"])
        self._spawn("courier", [str(ROOT / "tests" / "e2e" / "worker.py"), "delivery"])
        deadline = time.monotonic() + 60
        while True:
            try:
                with urllib.request.urlopen(ORIGIN + "/health/", timeout=5) as response:
                    if response.status == 200:
                        break
            except Exception:
                pass
            for name, (proc, _log) in self.processes.items():
                if proc.poll() is not None:
                    raise RuntimeError(f"{name} stopped at start; see {self.dir / (name + '.log')}")
            if time.monotonic() > deadline:
                raise RuntimeError("the web server did not answer /health/ within 60 s")
            time.sleep(0.5)

    def alive(self):
        return {name: proc.poll() is None for name, (proc, _log) in self.processes.items()}

    def stop(self):
        for proc, log in self.processes.values():
            if proc.poll() is None:
                proc.terminate()
        for proc, log in self.processes.values():
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
            log.close()
        # The AI worker's key (its credential file) and the mail sent (activation links) go with the run: no key or
        # link is left in a file.
        (self.dir / "ai-worker-credential.json").unlink(missing_ok=True)
        shutil.rmtree(self.dir / "mail", ignore_errors=True)
        if self.clamd:
            self.clamd.shutdown()
            self.clamd.server_close()

    # -- what the journeys use ---------------------------------------------------------------------------------
    def sweep(self, *business_ids):
        args = ["sweep"] + [x for b in business_ids for x in ("--business", str(b))]
        return self.manage(*args, role="worker")

    def wait_jobs(self, timeout=60):
        """Until no Procrastinate job is waiting or running (the files worker and the courier are real processes)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.psql("SELECT count(*) FROM procrastinate_jobs WHERE status IN ('todo','doing')") == "0":
                return
            time.sleep(0.5)
        raise AssertionError(
            "background jobs still waiting after %s s: %s"
            % (
                timeout,
                self.psql(
                    "SELECT string_agg(task_name||':'||status, ', ') FROM procrastinate_jobs WHERE status IN ('todo','doing')"
                ),
            )
        )

    def mails(self):
        """Every message the app sent, oldest first, as (to, subject, text)."""
        out = []
        for path in sorted((self.dir / "mail").glob("*.log"), key=lambda p: p.stat().st_mtime):
            for chunk in path.read_bytes().split(b"-" * 79):
                chunk = chunk.strip(b"\r\n")
                if not chunk:
                    continue
                msg = email.message_from_bytes(chunk, policy=email.policy.default)
                parts = [p for p in msg.walk() if p.get_content_type() == "text/plain"] or [msg]
                text = "\n".join(p.get_content() for p in parts if not p.is_multipart())
                out.append((str(msg["To"]), str(msg["Subject"]), text))
        return out

    def link_for(self, address, after=0):
        """The newest activation link mailed to `address` (never printed)."""
        found = [m for m in self.mails()[after:] if address in m[0]]
        for _to, _subject, text in reversed(found):
            match = re.search(re.escape(ORIGIN) + r"/activate/[0-9a-f-]{36}/#ticket=[A-Za-z0-9_\-]+", text)
            if match:
                return match.group(0)
        raise AssertionError(f"no activation link mailed to {address}")

    def start_ai_worker(self, firm_id, business_id):
        """The AI worker (tests/e2e/ai_worker.py) on a worker:claim credential that follows the firm, as the DGX's
        does: issued by issue_service_key into a file in the run's directory, never printed."""
        key = self.dir / "ai-worker-credential.json"
        key.unlink(missing_ok=True)
        self.manage(
            "issue_service_key",
            "--business",
            business_id,
            "--scope",
            "worker:claim",
            "--out",
            str(key),
            "--label",
            "SYNTHETIC e2e AI worker",
            "--follow-firm",
            firm_id,
        )
        self._spawn("ai-worker", [str(ROOT / "tests" / "e2e" / "ai_worker.py"), ORIGIN, str(key)])
