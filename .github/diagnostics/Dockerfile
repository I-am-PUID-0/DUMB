ARG BASE
FROM ${BASE}
# Add only an opt-in, read-only CLI. Preserve the original start and health checks.
COPY --chmod=0555 snapshot.py /usr/local/bin/dumb-snapshot
