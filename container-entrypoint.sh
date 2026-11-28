#!/usr/bin/env bash
set -euo pipefail

background_pids=()
tailscale_socket="${TS_SOCKET:-/tmp/tailscaled.sock}"

cleanup() {
    if [ "${#background_pids[@]}" -gt 0 ]; then
        kill "${background_pids[@]}" >/dev/null 2>&1 || true
    fi
}

trap cleanup EXIT INT TERM

start_tailscale() {
    if [ -z "${TS_AUTHKEY:-}" ]; then
        return 0
    fi

    local ts_statedir="${TS_STATE_DIR:-/var/lib/tailscale}"

    mkdir -p "$ts_statedir"
    tailscaled --state=mem: --statedir="$ts_statedir" --socket="$tailscale_socket" --tun=userspace-networking &
    local tsd_pid="$!"
    background_pids+=("$tsd_pid")

    for _ in $(seq 1 30); do
        [ -S "$tailscale_socket" ] && break
        sleep 1
    done
    if [ ! -S "$tailscale_socket" ]; then
        echo "PV D-A-CH Tailscale socket did not become ready." >&2
        return 1
    fi

    local up_args=(up --authkey="$TS_AUTHKEY")
    if [ -n "${TS_HOSTNAME:-}" ]; then
        up_args+=(--hostname="$TS_HOSTNAME")
    fi

    if tailscale --socket="$tailscale_socket" "${up_args[@]}"; then
        echo "PV D-A-CH Tailscale started."
    else
        echo "PV D-A-CH Tailscale up failed." >&2
        return 1
    fi
}

start_tailscale

case "${PV_DACH_QGIS_WEBHOOK_SERVER_ON:-false,,}" in
    1|true|yes|on)
        /usr/local/bin/pv-dach-qgis-webhook-start &
        webhook_pid="$!"
        background_pids+=("$webhook_pid")
        for ((attempt=0; attempt<60; attempt++)); do
            if ! kill -0 "$webhook_pid" 2>/dev/null; then
                wait "$webhook_pid"
                exit 1
            fi
            probe_status="$(curl -s --max-time 2 -o /dev/null -w '%{http_code}' -X POST \
                "http://127.0.0.1:${PV_DACH_QGIS_WEBHOOK_SERVER_PORT:-9000}/hooks/pv-dach-render" || true)"
            case "$probe_status" in
                000|503) sleep 0.25 ;;
                *) break ;;
            esac
        done
        if [ "$probe_status" != "403" ]; then
            echo "PV D-A-CH QGIS webhook start probe failed: HTTP ${probe_status:-none}." >&2
            kill "$webhook_pid" >/dev/null 2>&1 || true
            exit 1
        fi
        echo "PV D-A-CH QGIS webhook listening on 0.0.0.0:${PV_DACH_QGIS_WEBHOOK_SERVER_PORT:-9000}."
        if [ -n "${TS_AUTHKEY:-}" ]; then
            tailscale --socket="$tailscale_socket" serve --bg --http="${PV_DACH_QGIS_WEBHOOK_SERVER_PORT:-9000}" \
                "http://127.0.0.1:${PV_DACH_QGIS_WEBHOOK_SERVER_PORT:-9000}"
        fi
        ;;
esac

exec "$@"
