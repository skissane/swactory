# The controller's image. Workers run on their machines directly.
FROM ghcr.io/astral-sh/uv:0.13.7 AS uv

FROM python:3.14-slim AS builder

COPY --from=uv /uv /bin/

# Use the base image's Python, as one that uv downloaded would stay behind in this stage.
ENV UV_PYTHON_DOWNLOADS=never

WORKDIR /app

COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src

RUN uv sync --locked --no-dev --no-editable

RUN DJANGO_SECRET_KEY=only-for-collectstatic DJANGO_STATIC_ROOT=/app/static \
    .venv/bin/swactory collectstatic --noinput

FROM python:3.14-slim

# Links the image that CI pushes to GHCR to this repository.
LABEL org.opencontainers.image.source="https://github.com/skissane/swactory"

# Above 10000 to stay clear of a host's own users.
RUN groupadd --system --gid 10001 swactory \
    && useradd --system --uid 10001 --gid swactory --no-create-home --shell /usr/sbin/nologin swactory \
    && install -d -o swactory -g swactory -m 0700 /data

WORKDIR /data

COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /app/static /app/static

ENV PATH="/app/.venv/bin:${PATH}"
ENV PYTHONUNBUFFERED=1
# Compose makes the root filesystem read-only.
ENV PYTHONDONTWRITEBYTECODE=1
ENV DJANGO_DATABASE=/data/db.sqlite3
ENV DJANGO_STATIC_ROOT=/app/static
# An HTTPS proxy's requests come from Docker's network, not from 127.0.0.1, which is all gunicorn trusts by default.
# Compose publishes the port only on the host's loopback address, so no other machine can send these headers itself.
ENV FORWARDED_ALLOW_IPS=*

VOLUME /data
EXPOSE 8387
USER swactory

CMD ["gunicorn", "--bind", "0.0.0.0:8387", "--workers", "2", "--threads", "4", "--worker-tmp-dir", "/dev/shm", "--no-control-socket", "swactory.wsgi"]
