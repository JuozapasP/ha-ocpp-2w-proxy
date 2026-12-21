# The multi-architecture image includes s6, Bashio and Alpine's CA bundle.
FROM ghcr.io/home-assistant/base-python:3.13-alpine3.24

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt

RUN test -s "$SSL_CERT_FILE" \
    && PIP_EXTRA_INDEX_URL="" python3 -m pip install --no-cache-dir "websockets==15.0.1"

WORKDIR /opt/ocpp-2w-proxy
COPY ocpp-2w-proxy.py id_tags.py transactions.py render_config.py UPSTREAM_LICENSE ./
COPY run.sh /run.sh
RUN chmod 0755 /run.sh

ARG BUILD_VERSION=dev
ARG BUILD_ARCH="aarch64|amd64"
LABEL \
    io.hass.version="${BUILD_VERSION}" \
    io.hass.type="app" \
    io.hass.arch="${BUILD_ARCH}" \
    org.opencontainers.image.title="OCPP Two-Way Proxy" \
    org.opencontainers.image.description="Proxy one OCPP 1.6J charger to two CSMS backends" \
    org.opencontainers.image.source="https://github.com/JuozapasP/ha-ocpp-2w-proxy" \
    org.opencontainers.image.licenses="MIT"

CMD ["/run.sh"]
