# The controller's image. Workers run on their machines directly.
FROM ghcr.io/astral-sh/uv:0.13.7 AS uv

FROM python:3.15-slim AS builder

COPY --from=uv /uv /uvx /bin/

# Use the base image's Python: one uv downloaded would stay behind in this stage.
ENV UV_PYTHON_DOWNLOADS=never

WORKDIR /app

COPY pyproject.toml uv.lock manage.py README.md LICENSE ./
COPY src ./src

RUN uv sync --locked --no-dev

# A throwaway secret key: settings.py needs one to import, but collectstatic
# doesn't use it, and it mustn't be baked into the image.
RUN SWACTORY_STATIC_ROOT=/app/staticfiles SWACTORY_SECRET_KEY_FILE=/tmp/secret_key \
    .venv/bin/python manage.py collectstatic --noinput \
    && rm /tmp/secret_key

FROM python:3.15-slim

# Links the image CI pushes to GHCR to this repository.
LABEL org.opencontainers.image.source="https://github.com/skissane/swactory"

ARG SWACTORY_COMMIT_ID=""

WORKDIR /app

ENV PATH="/app/.venv/bin:${PATH}"
ENV PYTHONUNBUFFERED=1
# The root filesystem is read-only in Compose, so don't try to write bytecode.
ENV PYTHONDONTWRITEBYTECODE=1
ENV SWACTORY_STATIC_ROOT=/app/staticfiles
ENV SWACTORY_COMMIT_ID="${SWACTORY_COMMIT_ID}"
ENV SWACTORY_DATA_DIR=/data
ENV SWACTORY_DEBUG=0

# The user and group the containers run as (see compose/compose.yaml). Above
# 10000 to stay clear of typical host user and group IDs.
RUN groupadd --system --gid 10001 swactory \
    && useradd --system --uid 10001 --gid swactory --no-create-home --shell /usr/sbin/nologin swactory

COPY --from=builder /app /app

# The host scripts and Compose file of this commit, which install.py copies out
# to /opt/swactory/releases/<commit> and runs from there.
COPY install /app/host/install
COPY compose/compose.yaml /app/host/compose/compose.yaml

RUN install -d -o swactory -g swactory -m 0700 /data
VOLUME /data

EXPOSE 8387

USER swactory

# Threads, as a view can wait for the GitHub API while workers and pages poll.
CMD ["gunicorn", "swactory.wsgi", "--config", "python:swactory.gunicorn_conf", "--bind", "0.0.0.0:8387", "--workers", "2", "--threads", "4", "--worker-tmp-dir", "/dev/shm", "--no-control-socket"]
