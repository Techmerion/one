"""Run every probe against a fresh probe_techmerion and print a pass/fail table.

    python tools/probes/run_all.py [--quick] [--keep] [--only tenant,input,...]

Needs the local cluster (python tools/dev_postgres.py start). Drops and remakes probe_techmerion only, starts the app
on 127.0.0.1:8020 (PUBLIC_ORIGIN http://localhost:8020) with a files worker and a courier as techmerion_worker, the
scanner stand-in on 13310, builds the synthetic world, runs the probes in order, prints the table and stops the stack
(--keep leaves it running). --quick: 60 clients, 10 sessions for 15 s instead of 500, 50 for 60 s.
Logs: .runtime/probes/*.log and *.out; results: .runtime/probes/results.jsonl. Nothing secret is printed.
"""

import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

HERE = Path(__file__).resolve().parent
PROBES = [
    ("tenant", ["probe_tenant.py"]),
    ("input", ["probe_input.py"]),
    ("races", ["probe_races.py"]),
    ("ratelimit", ["probe_ratelimit.py"]),
    ("headers", ["probe_headers.py"]),
    ("load", ["probe_load.py"]),
    ("chaos", ["probe_chaos.py"]),
]


def run(name, argv):
    out_path = common.STATE / f"{name}.out"
    finished = common.STATE / f"{name}.done"
    finished.unlink(missing_ok=True)
    t = time.time()
    with out_path.open("w", encoding="utf-8") as out:
        proc = subprocess.Popen(
            [common.PY, str(HERE / argv[0]), *argv[1:]],
            cwd=common.ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env={**common.env("app"), "PYTHONIOENCODING": "utf-8", "PROBE_DONE": str(finished)},
        )
        for line in proc.stdout:
            out.write(line)
            if line.startswith(("FAIL", "INFO", "==")) or "Traceback" in line:
                print("   " + line.rstrip(), flush=True)
        proc.wait()
    return proc.returncode, time.time() - t, finished.exists()


def main():
    quick = "--quick" in sys.argv
    only = next(
        (
            a.split("=", 1)[1] if "=" in a else sys.argv[sys.argv.index(a) + 1]
            for a in sys.argv
            if a.startswith("--only")
        ),
        "",
    )
    chosen = [p for p in PROBES if not only or p[0] in only.split(",")]
    unknown = set(filter(None, only.split(","))) - {name for name, _argv in PROBES}
    if unknown or not chosen:  # a mistyped name ran nothing and passed
        raise SystemExit(
            f"Unknown probe(s): {', '.join(sorted(unknown)) or '(none chosen)'}; "
            f"they are {', '.join(name for name, _argv in PROBES)}"
        )
    if not common.port_open(int(common.test_env()["PGPORT"])):
        raise SystemExit("PostgreSQL is not running: python tools/dev_postgres.py start")
    common.RESULTS_FILE.unlink(missing_ok=True)
    print("== fresh probe_techmerion, stack and world", flush=True)
    subprocess.run([common.PY, str(HERE / "world.py"), "--fresh"], cwd=common.ROOT, check=True)
    # Every production process starts with check_security (deploy/compose.production.yml): it must pass on a database
    # migrated from this checkout, with the scanner stand-in answering.
    setup = common.Probe("0 setup")
    out = common.manage("check_security")
    last = (out.stdout.strip() or out.stderr.strip()).splitlines()[-1:] or [""]
    setup.check("check_security passes on a freshly migrated database", out.returncode == 0, last[0][:200])
    timings = {}
    try:
        for name, argv in chosen:
            if name == "load" and quick:
                argv = argv + ["60", "10", "15"]
            print(f"== {name}", flush=True)
            code, took, finished = run(name, argv)
            timings[name] = (code, took)
            # A probe that crashed, or stopped before its end, fails the run whatever its rows say.
            if not finished or code not in (0, 1):
                setup.check(
                    f"probe {name} ran to its end",
                    False,
                    f"exit {code}, {'finished' if finished else 'no completion record'}",
                )
    finally:
        if "--keep" not in sys.argv:
            common.stop_stack()
    rows = [json.loads(line) for line in common.RESULTS_FILE.read_text(encoding="utf-8").splitlines()]
    areas = {}
    for row in rows:
        a = areas.setdefault(row["area"], {"pass": 0, "fail": 0, "info": 0})
        a["pass" if row["ok"] else "info" if row["ok"] is None else "fail"] += 1
    print("\n| Area | Pass | Fail | Notes |\n|---|---|---|---|")
    for area, a in areas.items():
        print(f"| {area} | {a['pass']} | {a['fail']} | {a['info']} info |")
    failed = [r for r in rows if r["ok"] is False]
    if failed:
        print("\nFailed checks:")
        for r in failed:
            print(f"- [{r['area']}] {r['check']}: {r['detail']}")
    infos = [r for r in rows if r["ok"] is None]
    if infos:
        print("\nMeasurements and notes:")
        for r in infos:
            print(f"- [{r['area']}] {r['check']}: {r['detail']}")
    print("\nProbe run times: " + ", ".join(f"{k} {v[1]:.0f}s" for k, v in timings.items()))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
