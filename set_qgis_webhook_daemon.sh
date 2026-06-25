#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WEBHOOK_VERSION="${WEBHOOK_VERSION:-2.8.3}"
BIN_DIR="${HOME}/.local/bin"
UNIT_DIR="${ROOT}/.systemd"
USER_UNIT_DIR="${HOME}/.config/systemd/user"
UNIT_NAME="pv-dach-qgis-webhook.service"

case "$(uname -m)" in
    x86_64) webhook_arch=amd64 ;;
    aarch64|arm64) webhook_arch=arm64 ;;
    armv7l|armv6l) webhook_arch=arm ;;
    i386|i686) webhook_arch=386 ;;
    *) echo "Unsupported webhook architecture: $(uname -m)" >&2; exit 1 ;;
esac

mkdir -p "$BIN_DIR" "$UNIT_DIR" "$USER_UNIT_DIR"
tmp_dir="$(mktemp -d)"
trap 'rm -rf "$tmp_dir"' EXIT
curl -fsSL \
    "https://github.com/adnanh/webhook/releases/download/${WEBHOOK_VERSION}/webhook-linux-${webhook_arch}.tar.gz" \
    | tar -xz --strip-components=1 -C "$tmp_dir" "webhook-linux-${webhook_arch}/webhook"
install -m 0755 "$tmp_dir/webhook" "$BIN_DIR/webhook"

cat >"${UNIT_DIR}/${UNIT_NAME}" <<EOF
[Unit]
Description=PV D-A-CH QGIS webhook
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
WorkingDirectory=${ROOT}
ExecStart=/usr/bin/python3 ${ROOT}/qgis-webhook-launcher.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
EOF

ln -sfn "${UNIT_DIR}/${UNIT_NAME}" "${USER_UNIT_DIR}/${UNIT_NAME}"
systemctl --user daemon-reload
systemctl --user enable "$UNIT_NAME"
if python3 "$ROOT/qgis-webhook-launcher.py" --check; then
    systemctl --user restart "$UNIT_NAME"
else
    systemctl --user stop "$UNIT_NAME"
    echo "PV_DACH_QGIS_WEBHOOK_SERVER_ON=false; service installed but not started."
fi
systemctl --user --no-pager status "$UNIT_NAME" || true
