"""Local PostgreSQL for development and acceptance tests, without Docker.

Uses the PostgreSQL binaries bundled with the `pgserver` package. The cluster lives in .runtime/pg,
listens on 127.0.0.1 only, and is provisioned like CI: a table-owner role for migrations and a
non-owner, non-superuser, NOBYPASSRLS application role. Synthetic data only.

Needs the dev requirements:  pip install -r requirements-dev.txt

    python tools/dev_postgres.py start     # init (first run) + start + provision; writes .runtime/test.env
    python tools/dev_postgres.py migrate   # migrate as the owner role, then apply deploy/grants.sql
    python tools/dev_postgres.py run python manage.py check_security  # as the application role
    python tools/dev_postgres.py stop
"""

import base64
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = ROOT / ".runtime"
DATA = RUNTIME / "pg"
ENV_FILE = RUNTIME / "test.env"


def _saved_port():
    # One port for the cluster's whole life: the persisted environment wins over DEV_PGPORT.
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            if line.startswith("PGPORT="):
                return line.split("=", 1)[1]
    # Below the dynamic range (49152+): Windows reserves blocks there after a reboot and the bind fails.
    return os.getenv("DEV_PGPORT", "15432")


PORT = _saved_port()


def bin_dir() -> Path:
    import pgserver

    return Path(pgserver.__file__).parent / "pginstall" / "bin"


def run(*args, **kw):
    return subprocess.run([str(a) for a in args], check=True, **kw)


def load_env() -> dict:
    if ENV_FILE.exists():
        values = dict(
            line.split("=", 1) for line in ENV_FILE.read_text(encoding="utf-8").splitlines() if "=" in line
        )
        if "PGWORKER_PASSWORD" not in values:  # environments created before the worker role existed
            values["PGWORKER_PASSWORD"] = secrets.token_urlsafe(32)
            ENV_FILE.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
        return values
    values = {
        "TECHMERION_MODE": "test",
        "PUBLIC_ORIGIN": "http://localhost:8000",
        "ALLOWED_HOSTS": "localhost,127.0.0.1,testserver",
        "PGHOST": "127.0.0.1",
        "PGPORT": PORT,
        "PGDATABASE": "test_techmerion",
        "PGTESTDATABASE": "test_techmerion",
        "PGUSER": "techmerion_app",
        "PGPASSWORD": secrets.token_urlsafe(32),
        "PGOWNER_PASSWORD": secrets.token_urlsafe(32),
        "PGWORKER_PASSWORD": secrets.token_urlsafe(32),
        "DJANGO_SECRET_KEY": secrets.token_urlsafe(48),
        "DATA_CURRENT_KEY": "v1",
        "DATA_KEYS_JSON": json.dumps({"v1": base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()}),
    }
    RUNTIME.mkdir(exist_ok=True)
    ENV_FILE.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    return values


def superuser_sql(sql: str, db: str = "postgres"):
    run(
        bin_dir() / "psql",
        "-v",
        "ON_ERROR_STOP=1",
        "-h",
        "127.0.0.1",
        "-p",
        PORT,
        "-U",
        "postgres",
        "-d",
        db,
        "-c",
        sql,
    )


def _norm_dir(path) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def verify_own_cluster(port: str | None = None):
    """Refuse a PostgreSQL server whose data_directory is not this checkout's .runtime/pg."""
    target_port = str(port or PORT)
    probe = subprocess.run(
        [
            str(bin_dir() / "psql"),
            "-h",
            "127.0.0.1",
            "-p",
            target_port,
            "-U",
            "postgres",
            "-d",
            "postgres",
            "-tAc",
            "SHOW data_directory",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if probe.returncode != 0 or not probe.stdout.strip():
        raise SystemExit(
            f"No PostgreSQL server for this checkout is answering on 127.0.0.1:{target_port} "
            f"(expected {DATA}); run `python tools/dev_postgres.py start`."
        )
    actual = probe.stdout.strip()
    if _norm_dir(actual) != _norm_dir(DATA):
        raise SystemExit(
            f"Refusing PostgreSQL on 127.0.0.1:{target_port}: its data_directory is {actual!r}, "
            f"not this checkout's {str(DATA)!r}."
        )
    return actual


def ensure_timezones():
    """pgserver's Windows build ships without timezone data; borrow the IANA files from the tzdata package."""
    target = bin_dir().parent / "share" / "postgresql" / "timezone"
    if not (target / "UTC").exists():
        import shutil
        import tzdata

        shutil.copytree(Path(tzdata.__file__).parent / "zoneinfo", target, dirs_exist_ok=True)


def start():
    env = load_env()
    b = bin_dir()
    ensure_timezones()
    fresh = not (DATA / "PG_VERSION").exists()
    if fresh:
        DATA.mkdir(parents=True, exist_ok=True)
        run(b / "initdb", "-D", DATA, "-U", "postgres", "-A", "trust", "-E", "UTF8", "--locale=C")
    running = (
        subprocess.run([str(b / "pg_ctl"), "-D", str(DATA), "status"], capture_output=True).returncode == 0
    )
    if not running:
        # Detach the server's handles from ours; on Windows an inherited pipe keeps the caller waiting forever.
        run(
            b / "pg_ctl",
            "-D",
            DATA,
            "-o",
            f"-p {PORT} -c listen_addresses=127.0.0.1",
            "-l",
            RUNTIME / "pg.log",
            "-w",
            "start",
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    verify_own_cluster(PORT)
    provisioned = (
        subprocess.run(
            [
                str(b / "psql"),
                "-h",
                "127.0.0.1",
                "-p",
                PORT,
                "-U",
                "postgres",
                "-tAc",
                "SELECT 1 FROM pg_database WHERE datname='test_techmerion'",
            ],
            capture_output=True,
            text=True,
        ).stdout.strip()
        == "1"
    )
    if not provisioned:
        for name, key in [("techmerion_owner", "PGOWNER_PASSWORD"), ("techmerion_app", "PGPASSWORD")]:
            superuser_sql(
                f"CREATE ROLE {name} LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE PASSWORD '{env[key]}'"
            )
        superuser_sql("CREATE DATABASE test_techmerion OWNER techmerion_owner")
        for sql in [
            "REVOKE CREATE ON SCHEMA public FROM PUBLIC",
            "ALTER SCHEMA public OWNER TO techmerion_owner",
            "GRANT USAGE ON SCHEMA public TO techmerion_app",
            "ALTER DEFAULT PRIVILEGES FOR ROLE techmerion_owner IN SCHEMA public GRANT SELECT,INSERT,UPDATE,DELETE ON TABLES TO techmerion_app",
            "ALTER DEFAULT PRIVILEGES FOR ROLE techmerion_owner IN SCHEMA public GRANT USAGE,SELECT ON SEQUENCES TO techmerion_app",
        ]:
            superuser_sql(sql, "test_techmerion")
    worker = subprocess.run(
        [
            str(b / "psql"),
            "-h",
            "127.0.0.1",
            "-p",
            PORT,
            "-U",
            "postgres",
            "-tAc",
            "SELECT 1 FROM pg_roles WHERE rolname='techmerion_worker'",
        ],
        capture_output=True,
        text=True,
    ).stdout.strip()
    if worker != "1":
        superuser_sql(
            "CREATE ROLE techmerion_worker LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE "
            f"PASSWORD '{env['PGWORKER_PASSWORD']}'"
        )
        superuser_sql("GRANT techmerion_app TO techmerion_worker")
    print(f"PostgreSQL on 127.0.0.1:{PORT}; environment in {ENV_FILE.relative_to(ROOT)}")


def stop():
    run(bin_dir() / "pg_ctl", "-D", DATA, "-m", "fast", "stop")


def migrate():
    """Migrate as the table owner, then restrict the runtime role exactly as CI and production do."""
    env = {**os.environ, **load_env(), "PYTHONUTF8": "1", "PGUSER": "techmerion_owner"}
    verify_own_cluster(env.get("PGPORT", PORT))
    env["PGPASSWORD"] = env["PGOWNER_PASSWORD"]
    subprocess.run(
        [sys.executable, str(ROOT / "manage.py"), "migrate", "--noinput"], env=env, check=True, cwd=ROOT
    )
    subprocess.run(
        [
            str(bin_dir() / "psql"),
            "-v",
            "ON_ERROR_STOP=1",
            "-h",
            "127.0.0.1",
            "-p",
            PORT,
            "-d",
            env["PGDATABASE"],
            "-f",
            str(ROOT / "deploy" / "grants.sql"),
        ],
        env=env,
        check=True,
    )


def run_with_env(argv):
    """Run a command with the test environment: `run [--owner|--worker] CMD...` (owner = migrations,
    worker = background jobs that may list business ids)."""
    env = {**os.environ, **load_env(), "PYTHONUTF8": "1"}
    verify_own_cluster(env.get("PGPORT", PORT))
    if env.get("TECHMERION_RELEASE_GATE"):  # under the release gate nothing saved here chooses what runs
        env = {k: v for k, v in env.items() if not k.startswith("PYTEST_")}
    if argv and argv[0] == "--owner":
        argv = argv[1:]
        env.update(PGUSER="techmerion_owner", PGPASSWORD=env["PGOWNER_PASSWORD"])
    elif argv and argv[0] == "--worker":
        argv = argv[1:]
        env.update(PGUSER="techmerion_worker", PGPASSWORD=env["PGWORKER_PASSWORD"])
    env["PATH"] = str(bin_dir()) + os.pathsep + env.get("PATH", "")
    import shutil

    exe = sys.executable if argv[0] == "python" else shutil.which(argv[0], path=env["PATH"]) or argv[0]
    sys.exit(subprocess.run([exe, *argv[1:]], env=env).returncode)


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else "start"
    if command == "run":
        run_with_env(sys.argv[2:])
    {"start": start, "stop": stop, "migrate": migrate}[command]()
