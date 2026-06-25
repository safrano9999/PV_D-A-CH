#!/usr/bin/env bash
set -euo pipefail

TS_AUTHKEY="${QGIS_TS_AUTHKEY:-${TS_AUTHKEY:-}}"
TS_SOCKET="${QGIS_TS_SOCKET:-${TS_SOCKET:-/tmp/tailscaled.sock}}"
TS_STATE="mem:"
TS_STATEDIR="${QGIS_TS_STATEDIR:-${TS_STATEDIR:-/var/lib/tailscale}}"
TS_HOSTNAME="${TS_HOSTNAME:-qgis}"
TS_TUN="${QGIS_TS_TUN:-${TS_TUN:-tailscale0}}"
WEBHOOK_ENABLED="${PV_DACH_QGIS_WEBHOOK_SERVER_ON:-false}"

is_true() {
    case "${1,,}" in
        1|true|yes|on) return 0 ;;
        *) return 1 ;;
    esac
}

background_pids=()

cleanup() {
    tailscale --socket="$TS_SOCKET" logout >/dev/null 2>&1 || true
    if [ "${#background_pids[@]}" -gt 0 ]; then
        kill "${background_pids[@]}" >/dev/null 2>&1 || true
    fi
}

trap cleanup EXIT INT TERM

if [ -n "$TS_AUTHKEY" ]; then
    mkdir -p "$TS_STATEDIR"
    tailscaled --state="$TS_STATE" --statedir="$TS_STATEDIR" --socket="$TS_SOCKET" --tun="$TS_TUN" &
    tsd_pid="$!"
    background_pids+=("$tsd_pid")

    for _ in $(seq 1 30); do
        [ -S "$TS_SOCKET" ] && break
        sleep 1
    done

    if tailscale --socket="$TS_SOCKET" up \
        --ssh \
        --auth-key="$TS_AUTHKEY" \
        --hostname="$TS_HOSTNAME"; then
        :
    else
        echo "Tailscale up failed; starting QGIS without Tailscale SSH." >&2
        kill "$tsd_pid" >/dev/null 2>&1 || true
    fi
else
    echo "TS_AUTHKEY is empty; starting QGIS without Tailscale SSH." >&2
fi

if is_true "$WEBHOOK_ENABLED"; then
    /usr/local/bin/pv-dach-qgis-webhook-start &
    webhook_pid="$!"
    background_pids+=("$webhook_pid")
    sleep 1
    if ! kill -0 "$webhook_pid" 2>/dev/null; then
        echo "PV D-A-CH QGIS webhook failed to start." >&2
        wait "$webhook_pid"
    fi
    probe_status="$(curl -sS -o /dev/null -w '%{http_code}' -X POST \
        "http://127.0.0.1:${PV_DACH_QGIS_WEBHOOK_SERVER_PORT:-9000}/hooks/pv-dach-render" || true)"
    if [ "$probe_status" != "403" ]; then
        echo "PV D-A-CH QGIS webhook start probe failed: HTTP ${probe_status:-none}." >&2
        exit 1
    fi
    echo "PV D-A-CH QGIS webhook listening on 0.0.0.0:${PV_DACH_QGIS_WEBHOOK_SERVER_PORT:-9000}."
fi

if [ "$#" -gt 0 ]; then
    exec "$@"
fi

if [ -n "${webhook_pid:-}" ]; then
    wait "$webhook_pid"
    exit $?
fi

exec sleep infinity
