FROM node:22-bookworm-slim AS frontend
WORKDIR /build
COPY package.json package-lock.json ./
# Exactly the dependency graph CI audited.
RUN npm ci --ignore-scripts
COPY tools/build_frontend.mjs tools/
COPY static/ static/
RUN node tools/build_frontend.mjs
FROM python:3.13-slim-bookworm AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
# poppler-utils and Tesseract (Greek, English): a PDF of pictures is read on this server (extraction.ocr_text).
RUN apt-get update && apt-get install -y --no-install-recommends libmagic1 postgresql-client curl poppler-utils \
    tesseract-ocr tesseract-ocr-ell tesseract-ocr-eng && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.lock ./
# Exactly the audited, hash-locked set (tools/lock_dependencies.sh): an unknown file or hash fails the build.
RUN pip install --no-cache-dir --require-hashes --no-deps -r requirements.lock
RUN useradd --uid 10001 --create-home portal
# Allowlist only what the app runs. Never `COPY .`: a local .env (data keys, database passwords) would be baked
# into an image layer. Secrets arrive at runtime only (/run/techmerion/app.env). See also /.dockerignore.
COPY --chown=portal:portal manage.py /app/
COPY --chown=portal:portal apps/ /app/apps/
COPY --chown=portal:portal core/ /app/core/
COPY --chown=portal:portal config/ /app/config/
COPY --chown=portal:portal templates/ /app/templates/
COPY --chown=portal:portal static/ /app/static/
COPY --chown=portal:portal tools/ /app/tools/
COPY --chown=portal:portal deploy/grants.sql deploy/backup-role.sql /app/deploy/
COPY --chown=portal:portal docs/SCOPED_TABLES.json /app/docs/
COPY --from=frontend --chown=portal:portal /build/static/vendor /app/static/vendor
RUN mkdir -p /app/.runtime/ciphertext /app/.runtime/mail /app/staticfiles && chown -R portal:portal /app/.runtime /app/staticfiles
USER 10001
EXPOSE 8000
CMD ["gunicorn","config.wsgi:application","--no-control-socket","--bind","0.0.0.0:8000","--worker-class","gthread","--workers","1","--threads","8","--timeout","90","--access-logfile","/dev/null"]
