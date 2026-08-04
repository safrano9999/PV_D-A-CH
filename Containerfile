FROM public.ecr.aws/docker/library/ubuntu:24.04@sha256:561618e2c15bf2397621dd04f96926663a3b5616c189cf7e38db7e82f5c538ea

ENV PYTHONUNBUFFERED=1 \
    PV_DACH_QGIS_OUTPUT_DIR=/data/qgis_output
ARG WEBHOOK_VERSION=2.8.3
WORKDIR /opt/safrano9999/PV_D-A-CH

RUN set -eux; \
    . /etc/os-release; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
      ca-certificates \
      curl \
      gnupg \
      python3-pip \
      python3-venv; \
    curl -fsSL https://download.qgis.org/downloads/qgis-archive-keyring.gpg \
        -o /usr/share/keyrings/qgis-archive-keyring.gpg; \
    echo "deb [signed-by=/usr/share/keyrings/qgis-archive-keyring.gpg] https://qgis.org/ubuntu ${VERSION_CODENAME} main" \
        > /etc/apt/sources.list.d/qgis.list; \
    curl -fsSL "https://pkgs.tailscale.com/stable/ubuntu/${VERSION_CODENAME}.noarmor.gpg" \
        -o /usr/share/keyrings/tailscale-archive-keyring.gpg; \
    curl -fsSL "https://pkgs.tailscale.com/stable/ubuntu/${VERSION_CODENAME}.tailscale-keyring.list" \
        -o /etc/apt/sources.list.d/tailscale.list; \
    apt-get update; \
    apt-get install -y --no-install-recommends qgis python3-qgis tailscale; \
    case "$(dpkg --print-architecture)" in \
      amd64) webhook_arch=amd64 ;; \
      arm64) webhook_arch=arm64 ;; \
      armhf) webhook_arch=arm ;; \
      i386) webhook_arch=386 ;; \
      *) echo "Unsupported webhook architecture" >&2; exit 1 ;; \
    esac; \
    curl -fsSL "https://github.com/adnanh/webhook/releases/download/${WEBHOOK_VERSION}/webhook-linux-${webhook_arch}.tar.gz" \
        | tar -xz --strip-components=1 -C /usr/local/bin "webhook-linux-${webhook_arch}/webhook"; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/*

COPY requirements.txt /tmp/pv-dach-requirements.txt
RUN set -eux; \
    python3 -m venv --system-site-packages /opt/pv-dach-venv; \
    /opt/pv-dach-venv/bin/python -m pip install --upgrade pip; \
    /opt/pv-dach-venv/bin/pip install --no-cache-dir -r /tmp/pv-dach-requirements.txt; \
    printf '%s\n' \
      '#!/usr/bin/env bash' \
      'exec /opt/pv-dach-venv/bin/python -m uvicorn "$@"' \
      > /usr/local/bin/uvicorn; \
    chmod +x /usr/local/bin/uvicorn

COPY webui.py ./
COPY config.conf_example env.example ./
COPY PV_D-A-CH.toml calibration.toml map_sources.toml references.toml vision_questions.toml ./
COPY functions ./functions
COPY static ./static
COPY templates ./templates
COPY calibration ./calibration
COPY references ./references
COPY container-entrypoint.sh /usr/local/bin/pv-dach-container-entrypoint
COPY qgis-webhook-start.sh /usr/local/bin/pv-dach-qgis-webhook-start
COPY qgis-webhook-runner.py /usr/local/libexec/pv-dach-qgis-webhook-runner
COPY qgis-hooks.json.tmpl /etc/pv-dach/qgis-hooks.json.tmpl

RUN mkdir -p /data/qgis_output \
 && chmod +x \
      /usr/local/bin/pv-dach-container-entrypoint \
      /usr/local/bin/pv-dach-qgis-webhook-start \
      /usr/local/libexec/pv-dach-qgis-webhook-runner

EXPOSE 9000 11003
ENTRYPOINT ["/usr/local/bin/pv-dach-container-entrypoint"]
CMD ["bash", "-lc", "exec uvicorn webui:app --host 0.0.0.0 --port \"${PV_DACH_PORT:-11003}\""]
