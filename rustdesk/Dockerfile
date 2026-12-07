FROM rustdesk/rustdesk-server:1.1.16@sha256:8ecdab65deb7c84652a626380e31d11a8f1fbafd97916d57f95c20628f943c00 AS upstream

FROM debian:bookworm-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    awscli \
    ca-certificates \
    python3-cryptography \
    && apt-get clean \
    && find /var/lib/apt/lists -mindepth 1 -delete

COPY --from=upstream /usr/bin/hbbs /usr/bin/hbbr /usr/bin/
COPY state.py migrate_legacy_state.py /usr/local/bin/

ENTRYPOINT ["/usr/bin/python3", "-u", "/usr/local/bin/state.py"]
