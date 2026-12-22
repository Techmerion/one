# The AI worker: the app image (for the extraction code) plus the Claude Code CLI, locked by deploy/aiworker/.
# It holds no database or storage credentials: only the hub origin, its worker token and the model secrets, all as
# read-only files at run time. Build with --build-arg PORTAL_IMAGE=<the app image built from the same commit>.
ARG PORTAL_IMAGE
FROM node:22-bookworm-slim AS cli
WORKDIR /opt/claude
COPY deploy/aiworker/package.json deploy/aiworker/package-lock.json ./
# npm ci checks every package against the lock's integrity hashes; the postinstall links the native Linux binary.
RUN npm ci --omit=dev --no-audit --no-fund && ./node_modules/.bin/claude --version
FROM ${PORTAL_IMAGE}
# ffmpeg turns any voice note into 16 kHz mono WAV before transcription (dgx/speech.py).
USER root
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
USER 10001
COPY --from=cli /opt/claude /opt/claude
COPY --chown=portal:portal dgx/ /app/dgx/
ENV CLAUDE_BIN=/opt/claude/node_modules/.bin/claude
CMD ["python", "-m", "dgx.worker"]
