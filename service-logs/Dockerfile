FROM python:3.12-slim@sha256:4840d514c583a4d3d8cad3940e68dee6f0f6f3635c12fcd0a3d74c21a5b93a54

ARG SOURCE_REVISION=unknown
LABEL org.opencontainers.image.source="https://github.com/braingeneers/mission_control" \
      org.opencontainers.image.revision="${SOURCE_REVISION}"

WORKDIR /app
COPY collect.py common.py web.py ./
COPY static ./static
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 65534:65534
ENTRYPOINT ["python3"]
CMD ["web.py"]
