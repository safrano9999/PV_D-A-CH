#!/usr/bin/env bash
set -euo pipefail

case "${PV_DACH_QGIS_WEBHOOK_SERVER_ON:-false,,}" in
    1|true|yes|on)
        /usr/local/bin/pv-dach-qgis-webhook-start &
        webhook_pid="$!"
        sleep 1
        if ! kill -0 "$webhook_pid" 2>/dev/null; then
            wait "$webhook_pid"
        fi
        probe_status="$(curl -sS -o /dev/null -w '%{http_code}' -X POST \
            "http://127.0.0.1:${PV_DACH_QGIS_WEBHOOK_SERVER_PORT:-9000}/hooks/pv-dach-render" || true)"
        if [ "$probe_status" != "403" ]; then
            echo "PV D-A-CH QGIS webhook start probe failed: HTTP ${probe_status:-none}." >&2
            kill "$webhook_pid" >/dev/null 2>&1 || true
            exit 1
        fi
        echo "PV D-A-CH QGIS webhook listening on 0.0.0.0:${PV_DACH_QGIS_WEBHOOK_SERVER_PORT:-9000}."
        ;;
esac

exec "$@"
