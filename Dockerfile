FROM docker.io/qgis/qgis:latest

ENV PYTHONUNBUFFERED=1 \
    QT_QPA_PLATFORM=offscreen \
    HOME=/app/.qgis-home \
    PORT=8080

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3-pip \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt

RUN python3 -m pip install --break-system-packages --no-cache-dir -r /app/requirements.txt

COPY . /app

RUN mkdir -p /app/.qgis-home /app/output /app/qgis_output

EXPOSE 8080

CMD ["python3", "webui.py"]
