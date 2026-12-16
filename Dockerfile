FROM python:3.12-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    CASPV_APP_ROOT=/app \
    CASPV_CONFIG_DIR=/app/config \
    CASPV_DATA_DIR=/app/data \
    CASPV_ASSETS_DIR=/app/assets \
    CASPV_DEFAULTS_CONFIG_DIR=/app/defaults/config

# Systémové knihovny pro WeasyPrint (PDF/UA) + české fonty Liberation Sans & DejaVu
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpango-1.0-0 \
    libpangoft2-1.0-0 \
    libpangocairo-1.0-0 \
    libcairo2 \
    libgdk-pixbuf-2.0-0 \
    libffi-dev \
    shared-mime-info \
    fonts-liberation \
    fonts-dejavu-core \
    fontconfig \
    curl \
    && fc-cache -f \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd -g 1000 appuser && \
    useradd -u 1000 -g appuser -s /bin/bash -m appuser

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY pyproject.toml /app/pyproject.toml
COPY caspv_sdeleni /app/caspv_sdeleni
COPY assets /app/assets
COPY config /app/defaults/config
COPY tests /app/tests
COPY docker-entrypoint.sh /app/docker-entrypoint.sh

RUN pip install --no-cache-dir --no-deps -e /app && \
    mkdir -p /app/config /app/data/podklady /app/data/vydani /app/data/backups && \
    chmod +x /app/docker-entrypoint.sh && \
    chown -R appuser:appuser /app

USER 1000:1000

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8080/healthz || exit 1

ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["caspv", "serve", "--host", "0.0.0.0", "--port", "8080"]
