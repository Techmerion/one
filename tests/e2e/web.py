"""The web server for the live run: Django's own threaded development server (what runserver serves with), started
without runserver's migration check, which reads django_migrations; the runtime role may not (deploy/grants.sql).
Production serves the same WSGI application with gunicorn, which does not run on Windows."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from django.core.servers.basehttp import run  # noqa: E402
from django.core.wsgi import get_wsgi_application  # noqa: E402

run("127.0.0.1", int(sys.argv[1]), get_wsgi_application(), threading=True)
