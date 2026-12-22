"""The local release gate. GitHub CI stays fast; this runs the slow parts on one pinned commit:

    .venv/Scripts/python.exe tools/release_check.py [--allow-dirty] [--skip probes,journeys]

1. the commit: a clean checkout unless --allow-dirty (what is tested is what is released), new files not yet added
   counted as changes too (an untracked migration ran in the tests), the same commit and files at the end
   as at the start, and any git failure stops it;
2. migrations: the test database migrated, and no model change without its migration;
3. the rule tests, as CI runs them (tests/, as the runtime role);
4. the live journeys (tests/e2e/run.py) in release mode: check_security must pass, and a serious or critical
   accessibility finding, or a check that did not run, fails unless tests/e2e/axe_waivers.json waives it with a reason;
5. the probes (tools/probes/run_all.py): any failed check, crashed probe or probe that stopped early fails;
6. the inputs git does not hold: every installed package (node_modules) at the version package-lock.json
   names, and the vendored files (static/vendor) the same bytes as the package they are copied from
   (tools/build_frontend.mjs); their digests go into the summary, and must be the same at the end.

Needs the local cluster (python tools/dev_postgres.py start). Every step runs even after one fails, so one run names
every problem; the exit code is 1 if any failed. A step passes on what it ran, not only on its exit code:
PYTEST_* settings of the caller are not passed on (--collect-only ran nothing and passed), nor those saved in the test
environment; every test pytest collects, each parameter
apart, must have run, none skipped and none failed, for the rules and the journeys alike; and the accessibility check
must have run in this run. A summary with the commit goes to .runtime/release/<commit>.json.
Synthetic data only; nothing leaves the machine."""

import json
import os
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = (
    str(ROOT / ".venv" / "Scripts" / "python.exe")
    if (ROOT / ".venv" / "Scripts" / "python.exe").exists()
    else sys.executable
)
DB = [PY, str(ROOT / "tools" / "dev_postgres.py")]


RUN = ROOT / ".runtime" / "release"
# Not part of what is released: this machine's assistant settings (.claude/), never read by the app or its tests, and
# what the journeys write as their evidence, an output of the run, not an input.
OWN_FILES = (".claude/", "docs/evidence/e2e/")


def git(*args):
    done = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
    if done.returncode:
        raise SystemExit(f"git {' '.join(args)} failed ({done.returncode}): {done.stderr.strip()}")
    return done.stdout.rstrip()  # not lstrip: a status line begins with a space


def changes():
    """Changed and new files (not ignored ones), but OWN_FILES."""
    return "\n".join(
        line
        for line in git("status", "--porcelain", "--untracked-files=all").splitlines()
        if not line[3:].startswith(OWN_FILES)
    )


def gate_env(env=None):
    clean = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}  # nothing chooses what runs
    return {**clean, "PYTHONUTF8": "1", "TECHMERION_RELEASE_GATE": "1", **(env or {})}


def step(name, argv, env=None, check=None):
    print(
        f"\n== {name}: {' '.join(Path(a).name if os.sep in a or '/' in a else a for a in argv)}", flush=True
    )
    started = time.time()
    code = subprocess.run(argv, cwd=ROOT, env=gate_env(env)).returncode
    took = time.time() - started
    problem = check(started) if check and code == 0 else ""
    print(
        f"== {name}: {'passed' if code == 0 and not problem else problem or f'FAILED (exit {code})'} in {took:.0f} s",
        flush=True,
    )
    return {
        "step": name,
        "ok": code == 0 and not problem,
        "exit": code,
        "seconds": round(took),
        **({"problem": problem} if problem else {}),
    }


def junit_id(nodeid):
    """A pytest node id (tests/e2e/test_j01.py::test_x[a]) as a JUnit report names its case."""
    # The parameter may hold "::" itself (an IPv6 address): split the path only, as pytest's mangle_test_address does.
    path, bracket, params = nodeid.partition("[")
    parts = path.split("::")
    return (
        ".".join([parts[0].removesuffix(".py").replace("/", "."), *parts[1:-1]])
        + "::"
        + parts[-1]
        + bracket
        + params
    )


def collected(argv, quiet=1):
    """The tests a run is to execute: what pytest collects with the same arguments, each parameter apart."""
    done = subprocess.run(
        [*argv, "--collect-only", *["-q"] * quiet],
        cwd=ROOT,
        env=gate_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return {
        junit_id(line.strip())
        for line in done.stdout.splitlines()
        if "::" in line and not line.startswith(" ")
    }


def ran(report):
    """(the cases that passed, failed, skipped) from a JUnit report, each by its JUnit name."""
    cases = list(ET.parse(report).getroot().iter("testcase"))

    def name(c):
        return c.get("classname", "") + "::" + c.get("name", "")

    failed = {name(c) for c in cases if c.find("failure") is not None or c.find("error") is not None}
    skipped = {name(c) for c in cases if c.find("skipped") is not None}
    return {name(c) for c in cases} - failed - skipped, failed, skipped


def complete(report, started, expected):
    if not report.exists() or report.stat().st_mtime < started:
        return "FAILED: no report of the tests run"
    passed, failed, skipped = ran(report)
    missing = expected - passed - failed - skipped
    if not expected or failed or skipped or missing:
        return (
            f"FAILED: {len(passed)} passed of {len(expected)} collected, {len(failed)} failed, {len(skipped)} "
            f"skipped, {len(missing)} not run" + (f" (e.g. {sorted(missing)[0]})" if missing else "")
        )
    return ""


def journeys_ran(started, expected):
    axe = ROOT / "docs" / "evidence" / "e2e" / "axe.json"
    problem = complete(RUN / "journeys.xml", started, expected)
    if problem:
        return problem
    if (
        not axe.exists()
        or axe.stat().st_mtime < started
        or not json.loads(axe.read_text("utf-8")).get("axe_runs")
    ):
        return "FAILED: the accessibility check did not run"
    return ""


def inputs():
    """(digests of the inputs git does not hold, what disagrees with the lock or the package copied from)."""
    import hashlib

    def digest(path):
        return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None

    wrong, seen = [], {}
    lock = json.loads((ROOT / "package-lock.json").read_text("utf-8"))
    for key, package in sorted(lock.get("packages", {}).items()):
        installed = ROOT / key / "package.json"
        if (
            key.startswith("node_modules/") and installed.exists()
        ):  # an optional one for another platform is absent
            version = json.loads(installed.read_text("utf-8")).get("version")
            seen[key] = version
            if version != package.get("version"):
                wrong.append(f"{key} {version}, the lock {package.get('version')}")
    pdf = ROOT / "node_modules" / "pdfjs-dist"
    for vendored, source in (
        ("pdf.mjs", pdf / "build" / "pdf.mjs"),
        ("pdf.worker.mjs", pdf / "build" / "pdf.worker.mjs"),
        ("PDFJS-LICENSE", pdf / "LICENSE"),
    ):
        seen[f"static/vendor/{vendored}"] = digest(ROOT / "static" / "vendor" / vendored)
        if seen[f"static/vendor/{vendored}"] is None or seen[f"static/vendor/{vendored}"] != digest(source):
            wrong.append(f"static/vendor/{vendored} is not {source.relative_to(ROOT).as_posix()}")
    seen["package-lock.json"] = digest(ROOT / "package-lock.json")
    return seen, wrong


def main():
    skip = next(
        (
            a.split("=", 1)[1] if "=" in a else sys.argv[sys.argv.index(a) + 1]
            for a in sys.argv
            if a.startswith("--skip")
        ),
        "",
    ).split(",")
    commit = git("rev-parse", "--verify", "HEAD^{commit}")
    dirty = changes()
    results = []
    if dirty and "--allow-dirty" not in sys.argv:
        print(
            "The checkout has uncommitted changes; commit them (or pass --allow-dirty for a trial run):\n"
            + dirty
        )
        return 1
    results.append({"step": "commit", "ok": not dirty, "commit": commit, "dirty": bool(dirty)})
    used, wrong = inputs()
    results.append(
        {
            "step": "inputs git does not hold match the lock",
            "ok": not wrong,
            "inputs": used,
            **({"problem": "; ".join(wrong)} if wrong else {}),
        }
    )
    results.append(step("migrate the test database", [*DB, "migrate"]))
    results.append(
        step(
            "no model change without its migration",
            [*DB, "run", "--owner", "python", "manage.py", "makemigrations", "--check", "--dry-run"],
        )
    )
    RUN.mkdir(parents=True, exist_ok=True)
    rules = [*DB, "run", "python", "-m", "pytest", "tests", "-p", "no:logging"]
    planned = collected(rules)
    results.append(
        step(
            "rule tests",
            [*rules, "-q", f"--junitxml={RUN / 'rules.xml'}"],
            check=lambda started: complete(RUN / "rules.xml", started, planned),
        )
    )
    if "journeys" not in skip:
        journeys = [PY, str(ROOT / "tests" / "e2e" / "run.py")]
        planned = collected(journeys, quiet=2)  # run.py asks for -v
        results.append(
            step(
                "live journeys (release mode)",
                [*journeys, f"--junitxml={RUN / 'journeys.xml'}"],
                {"TECHMERION_RELEASE": "1"},
                check=lambda started: journeys_ran(started, planned),
            )
        )
    if "probes" not in skip:
        results.append(step("probes", [PY, str(ROOT / "tools" / "probes" / "run_all.py")]))
    # What was tested is still what is named: the same commit and the same files at the end.
    same = (
        git("rev-parse", "--verify", "HEAD^{commit}") == commit and changes() == dirty and inputs()[0] == used
    )
    results.append({"step": "commit unchanged during the run", "ok": same})
    passed = all(r["ok"] for r in results) and not [s for s in skip if s]
    out = RUN / f"{commit[:12]}.json"
    out.write_text(
        json.dumps(
            {
                "commit": commit,
                "at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "skipped": [s for s in skip if s],
                "passed": passed,
                "steps": results,
            },
            indent=1,
        ),
        encoding="utf-8",
    )
    print("\n| Step | Result |\n|---|---|")
    for r in results:
        print(f"| {r['step']} | {'pass' if r['ok'] else 'FAIL'} |")
    print(
        f"\nRelease gate for {commit[:12]}: {'PASSED' if passed else 'NOT PASSED'}"
        + (f" (skipped: {', '.join(s for s in skip if s)})" if any(skip) else "")
        + f". Summary: {out}"
    )
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
