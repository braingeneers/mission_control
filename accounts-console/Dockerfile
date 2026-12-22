FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64

ARG SOURCE_REVISION
LABEL org.opencontainers.image.source="https://github.com/braingeneers/mission_control" \
      org.opencontainers.image.revision="${SOURCE_REVISION}"

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && install -d -o 10001 -g 10001 -m 0700 /state /run/github-members /run/github-login
COPY app.py audit.py account_web.py accounts_admin.py membership.py invitation_web.py invitations.py keycloak.py ./
COPY github_client.py github_inventory.py github_setup.py github_store.py github_web.py github_worker.py ./
COPY templates/ templates/
COPY static/ static/

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 10001:10001
EXPOSE 8000
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--threads", "4", "app:create_app()"]
