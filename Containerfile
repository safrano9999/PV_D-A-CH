FROM docker.io/qgis/qgis:latest

ENV PYTHONUNBUFFERED=1
WORKDIR /opt/safrano9999/PV_D-A-CH

RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
      ca-certificates \
      python3-pip \
      python3-venv; \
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

RUN mkdir -p /data/qgis_output

EXPOSE 11003
CMD ["bash", "-lc", "exec uvicorn webui:app --host 0.0.0.0 --port \"${PV_DACH_PORT:-11003}\""]
