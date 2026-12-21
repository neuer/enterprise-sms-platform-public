FROM ghcr.io/astral-sh/uv:0.7.12@sha256:4faec156e35a5f345d57804d8858c6ba1cf6352ce5f4bffc11b7fdebdef46a38 AS uv-bin

FROM python:3.12-alpine@sha256:e6dae589c1c05976188fd3bd019afd091445fc533ed2ea29001beddc7368a9c8 AS builder

# Dependencies are built by uv; remove unused installers.
RUN python -m pip uninstall --yes pip \
    && rm -rf /usr/local/lib/python3.12/ensurepip

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH" \
    UV_LINK_MODE=copy

COPY --from=uv-bin /uv /uvx /bin/
WORKDIR /app

COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

FROM python:3.12-alpine@sha256:e6dae589c1c05976188fd3bd019afd091445fc533ed2ea29001beddc7368a9c8

# Dependencies are built by uv; remove unused installers.
RUN python -m pip uninstall --yes pip \
    && rm -rf /usr/local/lib/python3.12/ensurepip

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

# Retained signed packages; installation never consults a mutable mirror.
RUN --network=none --mount=type=bind,source=deploy/vendor-apk,target=/apks,ro \
    --mount=type=bind,source=deploy/install-retained-apk.sh,target=/install-retained-apk.sh,ro \
    sh /install-retained-apk.sh api

RUN adduser -D -u 10001 sms \
    && sed -i 's/^sms:!:[0-9]*:/sms:!:0:/' /etc/shadow \
    && mkdir -p \
      /var/lib/sms/beat \
      /var/lib/sms/imports \
      /var/lib/sms/exports \
      /var/lib/sms/raw-spill \
      /var/lib/sms/mock-catalog \
    && chown -R sms:sms /var/lib/sms \
    && chmod 0700 \
      /var/lib/sms/beat \
      /var/lib/sms/imports \
      /var/lib/sms/exports \
      /var/lib/sms/raw-spill \
      /var/lib/sms/mock-catalog

WORKDIR /app

COPY --from=builder /app/.venv ./.venv

# 多进程预热时避免各子进程重复编译依赖。运行时保持只读，不向应用目录写入。
RUN python -m compileall -q -j 1 /app/.venv/lib/python3.12/site-packages

COPY backend/app ./app
COPY backend/alembic.ini ./alembic.ini
COPY backend/migrations ./migrations
COPY backend/scripts_support ./scripts_support
COPY schema.sql ./schema.sql
COPY VERSION ./VERSION

# The release build context is materialized with private directory modes.  The
# runtime user still needs to traverse the application package and migration
# trees, so normalize only those copied runtime trees before dropping root.
RUN python -m compileall -q -j 1 /app/app /app/migrations /app/scripts_support \
    && find /app/app /app/migrations /app/scripts_support \
      -type d -exec chmod 0755 {} + \
    && find /app/app /app/migrations /app/scripts_support \
      -type f -exec chmod 0644 {} +

ARG APP_VERSION
ARG GIT_SHA=development
ARG SCHEMA_REVISION=development
ENV GIT_SHA="${GIT_SHA}" \
    SCHEMA_REVISION="${SCHEMA_REVISION}" \
    IMAGE_DIGEST="unresolved"
LABEL org.opencontainers.image.version="${APP_VERSION}" \
      org.opencontainers.image.revision="${GIT_SHA}" \
      com.sms-platform.schema-revision="${SCHEMA_REVISION}"

USER sms
EXPOSE 8000

CMD ["uvicorn", "app.main:gateway", "--host", "0.0.0.0", "--port", "8000", "--workers", "2", "--no-access-log"]
