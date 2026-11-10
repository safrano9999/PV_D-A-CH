#!/usr/bin/env bash
set -euo pipefail

is_true() {
    case "${1,,}" in
        1|true|yes|on) return 0 ;;
        *) return 1 ;;
    esac
}

if ! is_true "${PV_DACH_QGIS_WEBHOOK_SERVER_ON:-false}"; then
    exit 0
fi

port="${PV_DACH_QGIS_WEBHOOK_SERVER_PORT:-9000}"
token="${PV_DACH_QGIS_WEBHOOK_SERVER_TOKEN:-}"
if [ "${#token}" -lt 32 ] || [[ "$token" == example* ]]; then
    echo "PV_DACH_QGIS_WEBHOOK_SERVER_TOKEN is required when PV_DACH_QGIS_WEBHOOK_SERVER_ON=true." >&2
    exit 1
fi
case "$port" in
    ''|*[!0-9]*) echo "Invalid PV_DACH_QGIS_WEBHOOK_SERVER_PORT: $port" >&2; exit 1 ;;
esac
if [ "$port" -lt 1 ] || [ "$port" -gt 65535 ]; then
    echo "Invalid PV_DACH_QGIS_WEBHOOK_SERVER_PORT: $port" >&2
    exit 1
fi

export PV_DACH_QGIS_RUNNER="${PV_DACH_QGIS_RUNNER:-/usr/local/libexec/pv-dach-qgis-webhook-runner}"
exec webhook \
    -hooks /etc/pv-dach/qgis-hooks.json.tmpl \
    -template \
    -ip 0.0.0.0 \
    -port "$port"
