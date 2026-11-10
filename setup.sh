#!/usr/bin/env bash
set -euo pipefail
umask 077
cd -- "$(dirname -- "$(readlink -f -- "$0")")"
if (($#)); then
    echo 'Aufruf: ./setup.sh (ohne Optionen)' >&2
    exit 2
fi

# The shared SOT owns configuration and container rendering. Do not duplicate it.
export CONFIG_CONTAINER_NAME="${CONFIG_CONTAINER_NAME:-pv-dach-qgis}"
bash ./config.sh

# Native WebUI alternative; dependencies must already exist on that host.
python3 - "$PWD" "$CONFIG_CONTAINER_NAME" <<'PY'
from pathlib import Path
import sys

root, name = Path(sys.argv[1]), sys.argv[2]
if any(ord(char) < 32 for char in str(root)):
    raise SystemExit("The project path must not contain control characters")
python = next((root / directory / "bin/python" for directory in (".venv", "venv")
               if (root / directory / "bin/python").exists()), Path("/usr/bin/python3"))
def quoted(value):
    return '"' + str(value).replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%') + '"'

unit = root / f"{name}-baremetal.service"
unit.write_text(f'''[Unit]
Description=PV D-A-CH native WebUI/API
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
WorkingDirectory={str(root).replace('%', '%%')}
EnvironmentFile={str(root / (name + '_config.conf')).replace('%', '%%')}
EnvironmentFile={str(root / (name + '.env')).replace('%', '%%')}
ExecStartPre=/usr/bin/mkdir -p %h/.local/share/{name}/exports %h/.local/share/{name}/qgis_output
ExecStart=/usr/bin/env PV_DACH_SQLITE_FILE=%h/.local/share/{name}/pv_dach.sqlite3 PV_DACH_OSM_EXPORT_DIR=%h/.local/share/{name}/exports PV_DACH_QGIS_OUTPUT_DIR=%h/.local/share/{name}/qgis_output {quoted(python).replace('$', '$$')} -m uvicorn webui:app --host 127.0.0.1 --port 9000 --workers 1
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
UMask=0077

[Install]
WantedBy=default.target
''')
print(f"  Written: {unit}")
PY

printf '\nContainer (vorhandenes Image):\n'
printf '  mkdir -p ~/.config/containers/systemd\n'
printf '  ln -s %q ~/.config/containers/systemd/\n' "$PWD/$CONFIG_CONTAINER_NAME.container"
printf '  systemctl --user daemon-reload\n'
printf '  systemctl --user start %q\n' "$CONFIG_CONTAINER_NAME.service"
printf '\nAlternativ Bare Metal (native WebUI/API, Abhängigkeiten vorab installieren):\n'
printf '  mkdir -p ~/.config/systemd/user\n'
printf '  ln -s %q ~/.config/systemd/user/\n' "$PWD/$CONFIG_CONTAINER_NAME-baremetal.service"
printf '  systemctl --user daemon-reload\n'
printf '  systemctl --user enable --now %q\n' "$CONFIG_CONTAINER_NAME-baremetal.service"
