ARG BUILD_FROM=python:3.12-alpine
FROM $BUILD_FROM

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apk add --no-cache \
    bash \
    ca-certificates \
    curl \
    iproute2 \
    openssl \
    restic \
    sqlite \
    wireguard-tools

WORKDIR /opt/domopanel-companion

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY config.yaml ./config.yaml
COPY companion ./companion
COPY blueprints ./blueprints
COPY run.sh /run.sh
RUN sed -i 's/\r$//' /run.sh && chmod +x /run.sh

EXPOSE 8099

CMD ["/run.sh"]
