"""One Procrastinate worker for one queue, as production runs it (deploy/compose.production.yml):
`manage.py procrastinate worker --queues=<queue> --delete-jobs=successful`, the courier with no shutdown grace.

Two differences from the production command: on Windows psycopg's async driver needs the selector event loop, which is
not the default there; and the worker's connection pool is kept to two connections (one job at a time needs no
more), because the local PostgreSQL cluster is shared with other test runs and its 100 connections ran out."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

import procrastinate.psycopg_connector as connector  # noqa: E402
from django.core.management import execute_from_command_line  # noqa: E402

_init = connector.PsycopgConnector.__init__


def _small_pool(self, *args, **kwargs):
    kwargs.setdefault("min_size", 1)
    kwargs.setdefault("max_size", 2)
    _init(self, *args, **kwargs)


connector.PsycopgConnector.__init__ = _small_pool

queue = sys.argv[1]
extra = ["--shutdown-graceful-timeout=0"] if queue == "delivery" else []
execute_from_command_line(
    ["manage.py", "procrastinate", "worker", f"--queues={queue}", "--delete-jobs=successful", *extra]
)
