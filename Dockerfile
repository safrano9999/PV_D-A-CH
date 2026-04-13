FROM docker.io/qgis/qgis:latest

ENV PYTHONUNBUFFERED=1 \
    QT_QPA_PLATFORM=offscreen \
    HOME=/app/.qgis-home \
    PV_DACH_PORT=8080 \
    VIRTUAL_ENV=/opt/venv \
    PATH=/opt/venv/bin:$PATH

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3-pip python3-venv \
    && rm -rf /var/lib/apt/lists/*

RUN python3 -m venv /opt/venv

COPY requirements.txt /app/requirements.txt

RUN /opt/venv/bin/pip install --no-cache-dir --upgrade pip \
    && /opt/venv/bin/pip install --no-cache-dir -r /app/requirements.txt

COPY . /app

RUN mkdir -p /app/.qgis-home /app/output /app/qgis_output

EXPOSE 8080

CMD ["/opt/venv/bin/python", "webui.py"]
