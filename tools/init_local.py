"""Generate disposable local-development secrets. No service credentials are included in the repository.

python tools/init_local.py [file]     (.env by default; the demo keeps its own in .runtime/demo.env)
"""

import base64
import json
import secrets
import os
import sys
from pathlib import Path

root = Path(__file__).resolve().parents[1]
target = Path(sys.argv[1]) if len(sys.argv) > 1 else root / ".env"
if target.exists():
    raise SystemExit(f"{target} already exists; refusing to overwrite secrets")
key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
values = {
    "TECHMERION_MODE": "local",
    "DJANGO_SECRET_KEY": secrets.token_urlsafe(48),
    "DATA_CURRENT_KEY": "v1",
    # Quoted for a shell; config/settings.py takes the quotes off as a shell would.
    "DATA_KEYS_JSON": "'" + json.dumps({"v1": key}, separators=(",", ":")) + "'",
    "PUBLIC_ORIGIN": "http://localhost:8000",
    "ALLOWED_HOSTS": "localhost,127.0.0.1,testserver",
    "PGDATABASE": "techmerion",
    "PGHOST": "postgres",
    "PGPORT": "5432",
    "PGUSER": "techmerion_app",
    "PGPASSWORD": secrets.token_urlsafe(32),
    "PGOWNER_PASSWORD": secrets.token_urlsafe(32),
    "PGWORKER_PASSWORD": secrets.token_urlsafe(32),
    "PGSUPER_PASSWORD": secrets.token_urlsafe(32),
    "PRIVATE_STORAGE": "local",
    "CLAMAV_HOST": "clamav",
    "CLAMAV_PORT": "3310",
    "AI_KINDS": "none",
    "PRIVATE_WORKER_NETWORKS": "127.0.0.0/8,::1/128",
}
fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "w") as f:
    for k, v in values.items():
        f.write(k + "=" + v + "\n")
print(
    f"Created {target} with disposable secrets. Do not upload or commit it. No cloud accounts were contacted."
)
