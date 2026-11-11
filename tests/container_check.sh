#!/usr/bin/env bash
set -euo pipefail
image="${1:?image required}"
export PV_DACH_API_TOKEN=runner-only-api-token-not-for-deployment-0001
export PV_DACH_MCP_TOKEN=runner-only-mcp-token-not-for-deployment-0001
name=pv-dach-check
cleanup() { docker logs "$name" > container.log 2>&1 || true; docker rm -f "$name" >/dev/null 2>&1 || true; }
trap cleanup EXIT
docker run --rm --pull never --entrypoint /opt/pv-dach-venv/bin/python \
  -v "$PWD/tests:/tests:ro" "$image" -m unittest discover -s /tests -p 'test_*.py' -v
docker run -d --pull never --name "$name" \
  -v "$PWD/tests/runner-tiles.ini:/usr/share/qgis/python/plugins/quick_map_services/quickmapservices_contrib/data_sources/esri_satellite/metadata.ini:ro" \
  -e PV_DACH_API_TOKEN -e PV_DACH_MCP_TOKEN \
  -e PV_DACH_OVERPASS_URL=http://127.0.0.1:9081/api/interpreter \
  -p 127.0.0.1:9000:9000 -v "$PWD/tests:/tests:ro" "$image"
ready() {
  for attempt in $(seq 1 180); do
    if curl --max-time 5 -fsS -H "Authorization: Bearer $PV_DACH_API_TOKEN" http://127.0.0.1:9000/api/stats >/dev/null; then return; fi
    if [ "$(docker inspect -f '{{.State.Running}}' "$name")" != true ]; then docker logs "$name"; return 1; fi
    sleep 1
  done
  docker logs "$name"
  return 1
}
ready
timeout 300 docker exec -w /data/app "$name" /opt/pv-dach-venv/bin/python /tests/runtime_check.py
timeout 120 python tests/browser_check.py
docker restart "$name"
ready
timeout 300 docker exec -w /data/app "$name" /opt/pv-dach-venv/bin/python /tests/runtime_check.py
docker exec "$name" rpm -q qgis python3-qgis
docker exec "$name" /opt/pv-dach-venv/bin/pip freeze > resolved-packages.txt
