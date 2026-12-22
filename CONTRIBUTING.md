# Contributing

We keep this in our own time, **two hours a month at most**. That decides everything below, and we may stop at any time;
the licence lets you carry on without us.

- **Questions and requests:** no help with installing, hosting or adapting. An issue may stay unanswered or be closed.
- **Bugs:** what you did, what you expected, what happened, on which commit, with invented data. Never attach a real
  client's file, name, tax number or screenshot.
- **Changes:** small fixes with a test are the ones we can take. For anything larger, keep your own fork: we will most
  likely not have the time to review it.
- **Licence:** what you send comes under this repository's licence, and you confirm that it is yours to give.

## Running the tests

Python 3.13 and Node 22. No Docker is needed: a PostgreSQL for the tests comes with the development requirements and
keeps its files in `.runtime/`.

```
python -m pip install -r requirements-dev.txt
npm ci --ignore-scripts
npm run build
python tools/dev_postgres.py start
python tools/dev_postgres.py migrate
python tools/dev_postgres.py run python -m pytest tests -q
```

Before a pull request, also `ruff check .`, `ruff format --check .` and `python tools/check_invariants.py`. The browser
journeys are `python tests/e2e/run.py`. What GitHub runs is in `.github/workflows/quality.yml`.
