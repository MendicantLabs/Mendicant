# Mendicant app image: React SPA build (served same-origin by FastAPI) + Python runtime.
FROM node:22-bookworm-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e AS webbuild
WORKDIR /src/web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
# check-openapi-sync.mjs reads <repo>/openapi.json (one level above web/).
COPY openapi.json /src/openapi.json
RUN npm run build

FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/data \
    LANG=C.UTF-8

COPY requirements.lock /tmp/requirements.lock
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.lock \
    && rm -f /tmp/requirements.lock

WORKDIR /build
COPY pyproject.toml README.md LICENSE MANIFEST.in ./
COPY mendicant/ ./mendicant/
RUN pip install --no-cache-dir --no-deps . \
    && python -c "import mendicant, httpx; from mendicant.api.app import create_app; print('mendicant import ok')" \
    && rm -rf /build

WORKDIR /opt/mendicant

COPY scripts/offline_backup_restore.py /opt/scripts/offline_backup_restore.py
COPY --from=webbuild /src/web/dist /opt/mendicant/web/dist

RUN groupadd -g 10001 mendicant \
    && useradd -u 10001 -g 10001 -d /data -M -s /usr/sbin/nologin mendicant \
    && mkdir -p /data \
    && chown -R 10001:10001 /data

USER 10001:10001
VOLUME ["/data"]
EXPOSE 8787
STOPSIGNAL SIGTERM
HEALTHCHECK --interval=10s --timeout=5s --start-period=30s --retries=12 CMD ["python", "-c", "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8787/api/ready', timeout=3)"]
CMD ["mendicant", "serve", "--host", "0.0.0.0", "--port", "8787", "--allow-remote-bind"]
