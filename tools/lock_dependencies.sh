#!/bin/sh
set -eu
# Resolve the declared dependencies (requirements*.txt, dgx/requirements.txt) into hash-locked files.
# Universal resolution for Python 3.13 (the image and CI version), every wheel hash of each pinned version.
# Installs then use --require-hashes: the Dockerfile and CI install nothing that is not in a lock with its hash.
# Review the diff, run pip-audit on each lock, then commit; check that the locks still cover every declared
# requirement.
cd "$(dirname "$0")/.."
for pair in "requirements.txt requirements.lock" "requirements-test.txt requirements-test.lock" \
            "dgx/requirements.txt dgx/requirements.lock"; do
  set -- $pair
  uv pip compile "$1" --universal --python-version 3.13 --generate-hashes --no-header --quiet -o "$2"
done
npm install --package-lock-only --ignore-scripts
