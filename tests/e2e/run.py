"""Run the live end-to-end journeys (tests/e2e) in one command:

    .venv/Scripts/python.exe tests/e2e/run.py [pytest arguments, e.g. -k j04]

Sets TECHMERION_E2E=1 and runs pytest on tests/e2e without pytest-django: this process never opens a database; the
stack it starts uses its own (e2e_techmerion), never test_techmerion."""

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[0] = str(ROOT)  # not tests/e2e: its modules are imported as tests.e2e.*
os.environ.update(TECHMERION_E2E="1", PYTHONUTF8="1")
sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")
os.chdir(ROOT)
sys.exit(
    pytest.main(
        [
            "-p",
            "no:django",
            "-W",
            "ignore::pytest.PytestConfigWarning",
            str(ROOT / "tests" / "e2e"),
            "-v",
            *sys.argv[1:],
        ]
    )
)
