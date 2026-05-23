#!/usr/bin/env bash
set -euo pipefail

TS_AUTHKEY="${QGIS_TS_AUTHKEY:-${TS_AUTHKEY:-}}"
TS_SOCKET="${QGIS_TS_SOCKET:-${TS_SOCKET:-/tmp/tailscaled.sock}}"
TS_STATE="mem:"
TS_STATEDIR="${QGIS_TS_STATEDIR:-${TS_STATEDIR:-/var/lib/tailscale}}"
TS_HOSTNAME="${QGIS_TS_HOSTNAME:-${TS_HOSTNAME:-qgis}}"
TS_TUN="${QGIS_TS_TUN:-${TS_TUN:-tailscale0}}"

if [ -n "$TS_AUTHKEY" ]; then
    mkdir -p "$TS_STATEDIR"
    tailscaled --state="$TS_STATE" --statedir="$TS_STATEDIR" --socket="$TS_SOCKET" --tun="$TS_TUN" &
    tsd_pid="$!"

    for _ in $(seq 1 30); do
        [ -S "$TS_SOCKET" ] && break
        sleep 1
    done

    if tailscale --socket="$TS_SOCKET" up \
        --ssh \
        --auth-key="$TS_AUTHKEY" \
        --hostname="$TS_HOSTNAME"; then
        cleanup() {
            tailscale --socket="$TS_SOCKET" logout >/dev/null 2>&1 || true
            kill "$tsd_pid" >/dev/null 2>&1 || true
        }
        trap cleanup EXIT
    else
        echo "Tailscale up failed; starting QGIS without Tailscale SSH." >&2
        kill "$tsd_pid" >/dev/null 2>&1 || true
    fi
else
    echo "TS_AUTHKEY is empty; starting QGIS without Tailscale SSH." >&2
fi

if [ "$#" -gt 0 ]; then
    exec "$@"
fi

exec sleep infinity
