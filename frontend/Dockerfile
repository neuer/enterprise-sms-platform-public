FROM node:24-alpine@sha256:a0b9bf06e4e6193cf7a0f58816cc935ff8c2a908f81e6f1a95432d679c54fbfd AS build

WORKDIR /app
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --prefer-offline

COPY frontend .
COPY VERSION /VERSION
# Commit metadata affects the bundle, never the dependency installation layer.
ARG GIT_SHA=development
ARG SCHEMA_REVISION=development
ENV VITE_GIT_SHA="${GIT_SHA}" \
    VITE_SCHEMA_REVISION="${SCHEMA_REVISION}"
# Vite 会保留 public 文件的源权限，在构建层确保 Nginx 能读取所有发布资源。
RUN VITE_APP_VERSION="$(tr -d '\n' < /VERSION)" npm run build \
    && find /app/dist -type d -exec chmod 0755 {} + \
    && find /app/dist -type f -exec chmod 0644 {} +

FROM nginx:stable-alpine@sha256:3bc3836dc0be3b811f238210360bf8e7ca8a2d0effdae46160bf1f3578710051

# Retained signed packages; installation never consults a mutable mirror.
RUN --network=none --mount=type=bind,source=deploy/vendor-apk,target=/apks,ro \
    --mount=type=bind,source=deploy/install-retained-apk.sh,target=/install-retained-apk.sh,ro \
    sh /install-retained-apk.sh web

ARG APP_VERSION
ARG GIT_SHA
ARG SCHEMA_REVISION
LABEL org.opencontainers.image.version="${APP_VERSION}" \
      org.opencontainers.image.revision="${GIT_SHA}" \
      com.sms-platform.schema-revision="${SCHEMA_REVISION}"

COPY --from=build /app/dist /usr/share/nginx/html
COPY deploy/nginx-security-headers.conf /etc/nginx/browser-security-headers.conf
COPY deploy/nginx.conf /etc/nginx/nginx.conf
COPY deploy/runtime-upstreams/active-api.conf /etc/nginx/runtime-upstreams/active-api.conf
COPY deploy/trusted-proxies.conf /etc/nginx/trusted-proxies.conf
RUN chmod 0644 /etc/nginx/nginx.conf /etc/nginx/browser-security-headers.conf \
    /etc/nginx/runtime-upstreams/active-api.conf /etc/nginx/trusted-proxies.conf

EXPOSE 8080
USER 101:101
