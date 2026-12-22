# Running it for real clients

For the person who will run the server. `docker-compose.yml` in the root is the demo and nothing else; a real
installation starts from `deploy/compose.production.yml`. The app refuses to start in production with a setting
missing, and names it. That check does not make an installation safe: the person who runs it does.

## What you need first

- A Linux server with Docker, encrypted disks, automatic security updates and a firewall.
- PostgreSQL 17 with point-in-time recovery, reached over TLS that is verified in full.
- A private S3 bucket, and somewhere else for the encrypted backups.
- A mail relay for your own domain, a host name and its certificate.
- A private network (a VPN) for port 8443, which the office archive and the AI worker use. Never open it to the internet.
- A place for secrets that is not this repository, with a second copy of `DATA_KEYS_JSON`. **Without those keys every
  stored file and message is lost, also from the backups**, which on purpose do not hold them.

## Images

Build the three images from one commit, keep them, and put their digests in `release.env`: `deploy/Dockerfile`, then
`deploy/backup.Dockerfile` with `PORTAL_IMAGE` set to the first, and `deploy/aiworker.Dockerfile` the same way if you
will use AI.

## Database

1. As the database administrator, make the roles and the database as `deploy/postgres-init.sh` does, each role with its
   own password: an owner for migrations, the app's role, the worker's role. None may be a superuser or bypass row-level
   security. `deploy/backup-role.sql` makes the backup's role, which reads everything: only the backup may hold it.
2. As `techmerion_owner`: `python manage.py migrate`, then `deploy/grants.sql`. Both again at every update.

## Settings

`/run/techmerion/app.env`, readable by root alone:

| Setting | What it is |
|---|---|
| `TECHMERION_MODE` | `production` |
| `PUBLIC_ORIGIN`, `ALLOWED_HOSTS` | `https` and your host name; the host name |
| `DJANGO_SECRET_KEY`, `TOKEN_PEPPER` | Two long random values. Changing the pepper ends every device and key |
| `DATA_CURRENT_KEY`, `DATA_KEYS_JSON` | The keys that encrypt files and texts: a name and 32 random bytes in URL-safe base64 for each, as `tools/init_local.py` writes them |
| `PGHOST`, `PGPORT`, `PGDATABASE`, `PGUSER`, `PGPASSWORD` | The database, as `techmerion_app` |
| `PGSSLMODE`, `PGSSLROOTCERT` | `verify-full` and `/run/secrets/db/ca.crt` |
| `PRIVATE_STORAGE` | `s3` |
| `S3_BUCKET`, `S3_ENDPOINT`, `S3_REGION`, `S3_ACCESS_KEY`, `S3_SECRET_KEY` | The private bucket |
| `CLAMAV_HOST` | `clamav` |
| `EMAIL_BACKEND` | `django.core.mail.backends.smtp.EmailBackend` |
| `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `DEFAULT_FROM_EMAIL` | The mail relay and your own sender |
| `WEBPUSH_PUBLIC_KEY`, `WEBPUSH_PRIVATE_KEY`, `WEBPUSH_SUBJECT` | Optional: notices on phones |
| `TRUSTED_PROXY_NETWORKS` | `172.30.0.10/32`, the edge's fixed address |
| `PRIVATE_WORKER_NETWORKS` | `172.30.0.11/32` with the AI worker, and the VPN address of the office archive |
| `AI_KINDS` | `none`, unless you decide otherwise ([AI_BACKENDS.md](integrations/AI_BACKENDS.md)) |
| `BACKUP_KEEP_DAILY`, `BACKUP_KEEP_WEEKLY`, `BACKUP_KEEP_MONTHLY` | The same three as in `backup.env`; the privacy page says them |
| `DEPLOYMENT_REVIEWED` | `true`, once a person has gone through this page |

And what the legal pages say about you:

| Setting | What it is |
|---|---|
| `OFFICE_LEGAL_NAME`, `OFFICE_ADDRESS`, `OFFICE_AFM`, `OFFICE_EMAIL` | Your firm |
| `OFFICE_GEMI` | Its GEMI number, if it has one |
| `OFFICE_HOSTING`, `OFFICE_EMAIL_PROVIDER` | Who hosts it and who carries its email, with the country |
| `OFFICE_BACKUP_LOCATION` | Where the second copy of the backups is |
| `OFFICE_AI_PROVIDERS` | Required with AI on: who runs it, and where |
| `OFFICE_OTHER_PROCESSORS` | Anyone else who handles the data for you |
| `OFFICE_SOURCE_URL` | Where your changed source code is, if you changed it |

`templates/privacy.html`, `terms.html` and `security.html` are a starting text, not legal advice. To use your own, put
files with the same names in a folder and name it in `LOCAL_TEMPLATES`. When the words change, change `TERMS_VERSION`:
everyone is asked to accept again.

`sweep.env` holds only `PGUSER=techmerion_worker` and its password. `release.env` and `backup.env` are described in
`deploy/compose.production.yml`, `deploy/techmerion-backup.service` and `tools/backup.py`. In `deploy/nginx.conf`, put
your host name in place of `app.example.test`, and the certificate in `/run/techmerion/tls`.

## First start

1. Start the services, then run `python manage.py check_security` and `python manage.py check_providers` in the app's
   container. The second tries every outside service with invented data.
2. `python manage.py bootstrap_office` makes your firm and prints the first administrator's one-time link. It runs once.
3. Go through it with an invented client, from the invitation to a published report, before a real one.

## Every day after

- **Backups:** `deploy/techmerion-backup.timer` runs one a day. A backup nobody has restored is a guess: on a schedule,
  restore one into a disposable database with `tools/restore_check.py` and open its files with `tools/restore_verify.py`.
- **Watching:** `deploy/techmerion-monitor.timer` reports every five minutes and `techmerion-alert@.service` sends what
  failed to an address you choose (`ALERT_URL` in `/run/techmerion/alert.env`). `/health/status/` shows it in short.
- **Updates:** a backup, the new images, the migrations and grants, then the services. Keep the previous images.
- **What leaves the server:** published reports leave after 30 days. What clients send stays until the office keeps its
  own archive (`tools/office_archive.py`) and you set `RELAY_PURGE=true`. Not before: it deletes the server's copy.
