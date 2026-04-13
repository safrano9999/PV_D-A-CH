podman run --name qgis --rm \
    -e HOME=/home/ubuntu \
    -e QT_QPA_PLATFORM=offscreen \
    -v /home/openclaw/safrano9999/PV_D-A-CH:/data:rw \
    -v /home/openclaw/safrano9999/PV_D-A-CH/.qgis-home:/home/ubuntu:rw \
    docker.io/qgis/qgis:latest \
    sleep infinity
