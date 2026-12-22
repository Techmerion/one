# Dedicated backup runtime: the reviewed app image plus a pg_dump matching the PostgreSQL 17 server and restic
# (with an SSH client for the off-site SFTP copy).
# Built FROM the exact app image digest, so the Python dependency set is the same hash-locked one. Runs as its own
# uid with only backup.env (read-only BYPASSRLS backup role, read-only S3 key, restic repository and password file).
#   docker build -f deploy/backup.Dockerfile --build-arg PORTAL_IMAGE=<reviewed app image digest> -t <backup tag> .
ARG PORTAL_IMAGE
FROM ${PORTAL_IMAGE}
USER root
# PostgreSQL's own apt repository (Debian bookworm ships client 15; pg_dump must be >= the server major, 17).
# The repository key is checked against its published fingerprint before apt trusts it.
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates gnupg restic openssh-client  && install -d /usr/share/postgresql-common/pgdg  && curl -fsSL -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc https://www.postgresql.org/media/keys/ACCC4CF8.asc  && gpg --show-keys --with-colons /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc     | grep -q '^fpr:::::::::B97B0AFCAA1A47F044F244A07FCC7D46ACCC4CF8:$'  && echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] https://apt.postgresql.org/pub/repos/apt bookworm-pgdg main"     > /etc/apt/sources.list.d/pgdg.list  && apt-get update && apt-get install -y --no-install-recommends postgresql-client-17  && apt-get purge -y gnupg && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*
ENV PATH=/usr/lib/postgresql/17/bin:$PATH
RUN useradd --uid 10002 --create-home backup-runner && install -d -o 10002 -g 10002 /work
USER 10002
WORKDIR /app
ENTRYPOINT ["sh", "-c", "exec python -m tools.backup --work \"/work/run-$(date +%s)\""]
