import json
import os
from pathlib import Path
from urllib.parse import urlsplit
from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent


def _read_env_file(path):
    """A local `.env` (KEY=value lines) for development; what the environment already says wins, as with
    python-dotenv, which this replaces. Servers pass their settings as environment variables."""
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.strip().removeprefix("export ").partition("=")
            if sep and key and not key.startswith("#"):
                os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


_read_env_file(BASE_DIR / ".env")
MODE = os.getenv("TECHMERION_MODE", "local")
DEBUG = MODE == "local"
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "")
if len(SECRET_KEY) < 32:
    raise ImproperlyConfigured(
        "Generate local-only secrets with python tools/init_local.py; production uses a vault"
    )
# The pepper behind every stored token hash (core.crypto.token_digest: device keys, activation links, office keys,
# service credentials, leases, push bindings). Not set, or empty: the Django secret, as it always was, so every stored
# hash verifies as before. To separate the two without ending any key, TOKEN_PEPPER takes the Django secret's value of
# that day and DJANGO_SECRET_KEY then gets a new one; any other value locks out
# every device and key until it is put right. App code never hashes with SECRET_KEY itself (CRYPTO-06).
TOKEN_PEPPER = os.environ.get("TOKEN_PEPPER", "") or SECRET_KEY
if len(TOKEN_PEPPER) < 32:
    raise ImproperlyConfigured(
        "TOKEN_PEPPER is too short: leave it out, or give it the Django secret it replaces"
    )
PUBLIC_ORIGIN = os.getenv("PUBLIC_ORIGIN", "http://localhost:8000").rstrip("/")
if MODE not in {"local", "test", "production"}:
    raise ImproperlyConfigured("Unknown TECHMERION_MODE")
if MODE != "production" and urlsplit(PUBLIC_ORIGIN).hostname not in {
    "localhost",
    "127.0.0.1",
    "::1",
    "testserver",
}:
    raise ImproperlyConfigured("Local/test mode cannot use a public origin")
DATA_KEYS_JSON = os.environ.get("DATA_KEYS_JSON", "{}")
DATA_CURRENT_KEY = os.getenv("DATA_CURRENT_KEY", "v1")
from core.crypto import Envelope  # noqa: E402 (imported where the keys are checked, after they are read)

Envelope(json.loads(DATA_KEYS_JSON), DATA_CURRENT_KEY)
DB_NAME = os.getenv("PGDATABASE", "techmerion")
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": DB_NAME,
        "USER": os.getenv("PGUSER", "techmerion_app"),
        "PASSWORD": os.getenv("PGPASSWORD", ""),
        "HOST": os.getenv("PGHOST", "127.0.0.1"),
        "PORT": os.getenv("PGPORT", "5432"),
        "CONN_MAX_AGE": 60,
        "CONN_HEALTH_CHECKS": True,
        "OPTIONS": {
            "options": "-c statement_timeout=15000 -c idle_in_transaction_session_timeout=30000",
            **({"sslmode": os.environ["PGSSLMODE"]} if os.getenv("PGSSLMODE") else {}),
            **({"sslrootcert": os.environ["PGSSLROOTCERT"]} if os.getenv("PGSSLROOTCERT") else {}),
        },
        "TEST": {"NAME": os.getenv("PGTESTDATABASE", "test_techmerion")},
    }
}
ALLOWED_HOSTS = os.getenv("ALLOWED_HOSTS", "localhost,127.0.0.1,testserver").split(",")
INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.staticfiles",
    "procrastinate.contrib.django",
] + [
    "apps." + name
    for name in "accounts businesses documents publishing numbers messaging obligations notifications updates decisions approvals ai_jobs audit relay".split()
]
# The headers middleware sits outside WhiteNoise so static responses get the same security headers.
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "core.middleware.SecurityHeadersMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "core.middleware.FileBudget",  # before the CSRF check, which reads the request body
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "core.middleware.DeviceBindingMove",
]
ROOT_URLCONF = "config.urls"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        # LOCAL_TEMPLATES: a folder of the office's own pages, read first. A privacy.html or terms.html there takes the
        # place of the one here, without a change to the code; give TERMS_VERSION a new date with each new text.
        "DIRS": [*filter(None, [os.getenv("LOCAL_TEMPLATES")]), BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "core.context.installation",
            ],
            "builtins": ["core.templatetags.labels"],
        },
    }
]
WSGI_APPLICATION = "config.wsgi.application"
AUTH_USER_MODEL = "accounts.Person"
AUTHENTICATION_BACKENDS = ["django.contrib.auth.backends.ModelBackend"]
# Nobody has a password here. The first hasher makes the record of a device's PIN (accounts.services.pin_record):
# scrypt, from Python's own library, so no package is added.
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.ScryptPasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
]
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 14}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
]
SESSION_COOKIE_NAME = "__Host-techmerion" if MODE == "production" else "techmerion_session"
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SECURE = MODE == "production"
# Lax, not Strict: a link tapped in an email or a chat is a cross-site top-level GET and must arrive signed in.
# Every state change is POST + CSRF token, and GET views only read.
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_AGE = 60 * 60 * 12
SESSION_SAVE_EVERY_REQUEST = False
CSRF_COOKIE_SECURE = MODE == "production"
# __Host- in production, as the session's: only this host may set it (Secure, Path=/, no Domain), so no app on a
# sibling subdomain of the same domain can plant one. Plain http on localhost cannot keep such a cookie, so test and
# local runs keep the plain names. static/app.js reads either.
CSRF_COOKIE_NAME = "__Host-csrftoken" if MODE == "production" else "csrftoken"
# The cookie that ties a session to its device (core/http.py), likewise; one under the old name is read once and moved.
DEVICE_BINDING_COOKIE = "__Host-device_binding" if MODE == "production" else "device_binding"
CSRF_COOKIE_HTTPONLY = False
CSRF_COOKIE_SAMESITE = "Strict"
CSRF_TRUSTED_ORIGINS = [PUBLIC_ORIGIN]
CSRF_FAILURE_VIEW = "core.http.csrf_refused"  # words and a way back
SECURE_SSL_REDIRECT = MODE == "production"
SECURE_HSTS_SECONDS = 31536000 if MODE == "production" else 0
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = False
# Only the bundled trusted reverse proxy may send this header. Never expose Gunicorn directly.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https") if MODE == "production" else None
LANGUAGE_CODE = "el"
TIME_ZONE = "Europe/Athens"
USE_I18N = True
USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
STATIC_URL = "/static/"
WHITENOISE_ALLOW_ALL_ORIGINS = False  # no Access-Control-Allow-Origin: * on our scripts and styles
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]
STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
        "OPTIONS": {"location": str(BASE_DIR / ".runtime" / "ciphertext")},
    },
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}
PRIVATE_STORAGE = os.getenv("PRIVATE_STORAGE", "local")
S3_BUCKET = os.getenv("S3_BUCKET", "")
S3_ENDPOINT = os.getenv("S3_ENDPOINT", "")
S3_REGION = os.getenv("S3_REGION", "")
S3_ACCESS_KEY = os.getenv("S3_ACCESS_KEY", "")
S3_SECRET_KEY = os.getenv("S3_SECRET_KEY", "")
# How the provider expects bucket addressing (virtual-host or path); the privacy probe uses the same resolution.
S3_ADDRESSING_STYLE = os.getenv("S3_ADDRESSING_STYLE", "auto")
# Any public alias or CDN origin in front of the bucket (comma-separated https base URLs): each must refuse.
S3_PUBLIC_ALIASES = [
    u.strip().rstrip("/") for u in os.getenv("S3_PUBLIC_ALIASES", "").split(",") if u.strip()
]
if PRIVATE_STORAGE == "s3":
    STORAGES["default"] = {
        "BACKEND": "storages.backends.s3.S3Storage",
        "OPTIONS": {
            "bucket_name": S3_BUCKET,
            "endpoint_url": S3_ENDPOINT,
            "region_name": S3_REGION,
            "access_key": S3_ACCESS_KEY,
            "secret_key": S3_SECRET_KEY,
            "default_acl": None,
            "file_overwrite": False,
            "querystring_auth": True,
            # Finite timeouts and bounded retries: storage I/O never runs under a business lock, but must not hang.
            "client_config": __import__("botocore.config", fromlist=["Config"]).Config(
                connect_timeout=5,
                read_timeout=30,
                retries={"max_attempts": 3, "mode": "standard"},
                s3={"addressing_style": S3_ADDRESSING_STYLE},
            ),
        },
    }
MAX_UPLOAD_BYTES = 64 * 1024 * 1024
DATA_UPLOAD_MAX_MEMORY_SIZE = MAX_UPLOAD_BYTES + 1024 * 1024
FILE_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024
FILE_UPLOAD_PERMISSIONS = 0o600
FILE_UPLOAD_DIRECTORY_PERMISSIONS = 0o700
# The web container's memory, written out so the numbers can be checked again (service `app` in
# deploy/compose.production.yml):
#   768 MB  the container's limit (mem_limit). Its /tmp is a tmpfs, which counts in it.
# ~150 MB  ONE gunicorn process with eight threads and its master, idle (the loaded app with its S3 client measured
#           about 95 MB). Pages, and files of a megabyte or less, are not counted and come out of the margin.
#   400 MB  FILE_MEMORY_BUDGET: what file work may hold at once (core/capacity.py). A large request reserves what it
#           takes before it starts: an upload three times its body (Django's temporary file in /tmp, the plain bytes,
#           the envelope), a download twice the file (envelope, plain bytes), a ZIP its files together plus the
#           largest. The largest of each: 195 MB (a 65 MB request, the edge's limit), 128 MB (a 64 MB file), 320 MB
#           (256 MB of files). So two full uploads run together (390 MB); a third waits ten seconds for room and is
#           then answered 503 with Retry-After.
# ~220 MB  margin.
# /tmp: the uploads the budget lets in spool at most a third of it there (133 MB); the tmpfs is 160 MB, so it cannot
# fill first. The budget is per process: with a second gunicorn process give each half (FILE_MEMORY_BUDGET_MB=200),
# which lets one full upload or one large ZIP run in each, and needs more than 768 MB for the two idle processes.
FILE_MEMORY_BUDGET = int(os.getenv("FILE_MEMORY_BUDGET_MB", "400")) * 1024 * 1024
# No silent localhost default in production: the scanner runs in its own container (compose service "clamav").
CLAMAV_HOST = os.getenv("CLAMAV_HOST", "" if MODE == "production" else "127.0.0.1")
CLAMAV_PORT = int(os.getenv("CLAMAV_PORT", "3310"))
EMAIL_BACKEND = os.getenv("EMAIL_BACKEND", "django.core.mail.backends.filebased.EmailBackend")
EMAIL_FILE_PATH = BASE_DIR / ".runtime" / "mail"
EMAIL_HOST = os.getenv("EMAIL_HOST", "")
EMAIL_PORT = int(os.getenv("EMAIL_PORT", "587"))
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = True
DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", "Techmerion <no-reply@example.test>")
EMAIL_TIMEOUT = int(os.getenv("EMAIL_TIMEOUT", "20"))  # seconds; never wait forever on SMTP
EMAIL_MESSAGE_ID_DOMAIN = os.getenv("EMAIL_MESSAGE_ID_DOMAIN", "techmerion.invalid")
WEBPUSH_PRIVATE_KEY = os.getenv("WEBPUSH_PRIVATE_KEY", "")
WEBPUSH_PUBLIC_KEY = os.getenv("WEBPUSH_PUBLIC_KEY", "")
WEBPUSH_SUBJECT = os.getenv("WEBPUSH_SUBJECT", "mailto:security@example.test")
PRIVATE_WORKER_NETWORKS = os.getenv("PRIVATE_WORKER_NETWORKS", "127.0.0.0/8,::1/128").split(",")
# The edge proxy's own address(es). Only these may vouch for X-Real-IP / X-Techmerion-Listener. Empty = no proxy.
TRUSTED_PROXY_NETWORKS = [n for n in os.getenv("TRUSTED_PROXY_NETWORKS", "").split(",") if n.strip()]
# Messages, office notes and the clients' own files leave the server after their 30 days only once the office archive
# holds them. Until the archive runs, none of these is purged. The office's files in the
# client's folders leave after their 30 days with this switch or without it (documents.expire_folder).
RELAY_PURGE = os.getenv("RELAY_PURGE", "false") == "true"
# The office this installation belongs to and its suppliers, as the legal pages name them (templates/privacy.html,
# terms.html, security.html). The pages are a starting text: the office has them read by its own lawyer first.
INSTALLATION = {
    name: os.getenv("OFFICE_" + name.upper(), "").strip()
    for name in (
        "legal_name",
        "address",
        "afm",
        "gemi",
        "email",
        "hosting",
        "email_provider",
        "backup_location",
        "ai_providers",
        "other_processors",
        # Where this installation's own source code is, for the link at the foot of every page: who runs a changed
        # copy offers its source to the people who use it (LICENSE, section 13).
        "source_url",
    )
}
# The date of the terms and the privacy page. Everyone is asked to accept them again when it changes.
TERMS_VERSION = os.getenv("TERMS_VERSION", "2026-12-22")
# How long the server's own backups stay, for the privacy page to say (section 3): the same three lines as in
# backup.env, where tools/backup.py prunes by them. All three or none; none means no period is set, and the page says
# that every backup stays.
try:
    from core.validation import backup_keep

    BACKUP_KEEP = backup_keep(*(os.getenv(f"BACKUP_KEEP_{unit}") for unit in ("DAILY", "WEEKLY", "MONTHLY")))
except ValueError:
    raise ImproperlyConfigured(
        "BACKUP_KEEP_DAILY, BACKUP_KEEP_WEEKLY and BACKUP_KEEP_MONTHLY: three positive whole numbers, or none"
    ) from None
# Which AI pieces this installation runs: a piece that is off
# queues nothing, so no copy of a client's words waits for a worker that never takes it, and is handed to no
# worker. Any piece brings the check before publication with it. Unset, empty or "none" in production: no AI, and a
# person reviews every report before it is published. Unset elsewhere: every piece. A worker's own WORKER_KINDS (dgx/.env.example) is the second
# fence. A piece goes into either list only after the privacy page names it as active.
AI_PIECES = (
    "publication_check",
    "transcribe",
    "draft_reply",
    "match_update",
    "narrate",
    "video",
    "voice_reply",
)
try:
    from core.validation import ai_pieces

    AI_KINDS = frozenset(ai_pieces(os.getenv("AI_KINDS"), MODE == "production", AI_PIECES))
except ValueError:
    raise ImproperlyConfigured(
        "AI_KINDS names a piece that does not exist; the pieces: " + ", ".join(AI_PIECES)
    ) from None
# The Windows app's signed package (TechmerionOne.msix, not part of this repository), offered by the activation page
# at /app/windows/. Empty: not offered, and computers activate in their browser.
WINDOWS_APP_FILE = os.getenv("WINDOWS_APP_FILE", "")
# Never silently downgrade a production deployment.
if MODE == "production":
    from core.validation import db_transport_error

    db_transport = db_transport_error(
        DATABASES["default"]["HOST"], os.getenv("PGSSLMODE", ""), os.getenv("PGSSLROOTCERT", "")
    )
    if db_transport:
        raise ImproperlyConfigured("Production database transport: " + db_transport)
    conditions = {
        "PUBLIC_ORIGIN": PUBLIC_ORIGIN.startswith("https://"),
        "DEBUG": not DEBUG,
        "PRIVATE_STORAGE": PRIVATE_STORAGE == "s3",
        "S3_BUCKET/S3_ENDPOINT/S3_REGION": bool(
            S3_BUCKET and S3_ENDPOINT.startswith("https://") and S3_REGION
        ),
        "CLAMAV_HOST": bool(CLAMAV_HOST),
        "EMAIL_BACKEND": EMAIL_BACKEND == "django.core.mail.backends.smtp.EmailBackend",
        "EMAIL_HOST": bool(EMAIL_HOST),
        # The relay takes only the office's own senders, and a refused notice is never tried again.
        "DEFAULT_FROM_EMAIL": "example.test" not in DEFAULT_FROM_EMAIL,
        "WEBPUSH_SUBJECT": not WEBPUSH_PRIVATE_KEY or "example.test" not in WEBPUSH_SUBJECT,
        "TRUSTED_PROXY_NETWORKS": bool(TRUSTED_PROXY_NETWORKS),
        "OFFICE_LEGAL_NAME/ADDRESS/AFM/EMAIL/HOSTING/EMAIL_PROVIDER": all(
            INSTALLATION[name]
            for name in ("legal_name", "address", "afm", "email", "hosting", "email_provider")
        ),
        "OFFICE_SOURCE_URL": not INSTALLATION["source_url"]
        or INSTALLATION["source_url"].startswith("https://"),
        "OFFICE_AI_PROVIDERS": not AI_KINDS or bool(INSTALLATION["ai_providers"]),
        "DEPLOYMENT_REVIEWED": os.getenv("DEPLOYMENT_REVIEWED") == "true",
    }
    missing = [name for name, ready in conditions.items() if not ready]  # names only, never values
    if missing:
        raise ImproperlyConfigured("Production configuration incomplete: " + ", ".join(missing) + "")
# techmerion.security (core/security_log.py): one JSON line for each refused sign-in or key, alone on standard output,
# where the container's log keeps it; everything else stays on standard error, from warnings up.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"line": {"format": "%(message)s"}},
    "handlers": {
        "console": {"class": "logging.StreamHandler"},
        "security": {"class": "logging.StreamHandler", "stream": "ext://sys.stdout", "formatter": "line"},
    },
    "loggers": {"techmerion.security": {"handlers": ["security"], "level": "INFO", "propagate": False}},
    "root": {"handlers": ["console"], "level": "WARNING"},
}
