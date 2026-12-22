"""The office's agent skill as one zip (tools/skill/techmerion-one-office, with the connector beside its script).

SKILL.md at the zip's root, scripts/tm.py with scripts/office_mcp.py (the connector, copied from tools/ at build time
so the zip needs nothing else), templates/*.csv, and the API's reference as docs/. Written to build/ (never committed),
then read back.

    python tools/build_office_skill.py [output.zip]
"""

import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SKILL = ROOT / "skill" / "techmerion-one-office"


def contents():
    files = {
        "SKILL.md": SKILL / "SKILL.md",
        "scripts/tm.py": SKILL / "scripts" / "tm.py",
        "scripts/office_mcp.py": ROOT / "office_mcp.py",
        "docs/OFFICE_API.md": ROOT.parent / "docs" / "integrations" / "OFFICE_API.md",
    }
    files.update({f"templates/{path.name}": path for path in sorted((SKILL / "templates").glob("*.csv"))})
    return files


def build(target):
    files = contents()
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, path in files.items():
            archive.write(path, name)
    with zipfile.ZipFile(target) as archive:  # read back: every file whole and the same bytes
        if archive.testzip() is not None or sorted(archive.namelist()) != sorted(files):
            raise SystemExit(f"{target}: the zip did not read back whole")
        for name, path in files.items():
            if archive.read(name) != path.read_bytes():
                raise SystemExit(f"{target}: {name} differs from its source")
    return target, len(files)


if __name__ == "__main__":
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT.parent / "build" / "techmerion-one-office.zip"
    built, count = build(out)
    print(f"{built} ({count} files, read back)")
