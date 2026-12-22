"""Serve the app for the probes on 127.0.0.1 (gunicorn does not run on Windows, and `manage.py runserver` reads
django_migrations at start, which the runtime role may not). The app is config.wsgi as in production; the HTTP
server is Django's own threaded one (HTTP/1.1 keep-alive, a thread per connection). Run it as the runtime role
(techmerion_app) with the probe environment (tools/probes/common.py does both).

    python tools/probes/serve.py [port]
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8020

if __name__ == "__main__":
    from django.core.servers.basehttp import WSGIServer, run
    from django.core.wsgi import get_wsgi_application

    WSGIServer.request_queue_size = 256
    app = get_wsgi_application()
    # A thread per connection here, not gunicorn's two long-lived workers: a connection kept for CONN_MAX_AGE by a
    # thread that then ends is left open until it is collected, and on the shared cluster (100 slots, other agents'
    # tests too) that ran it out of connections. Each request closes its own, as a short-lived thread should.
    from django.conf import settings

    settings.DATABASES["default"]["CONN_MAX_AGE"] = 0
    print(f"serving on 127.0.0.1:{PORT}", flush=True)
    run("127.0.0.1", PORT, app, ipv6=False, threading=True)
