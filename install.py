#!/usr/bin/env python3
"""PV D-A-CH Installer – venv anlegen/updaten, Dependencies installieren."""

import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
VENV = HERE / "venv"
REQ = HERE / "requirements.txt"
QGIS_HOME = HERE / ".qgis-home"

# Packages die bei jedem Lauf upgegradet werden
ALWAYS_UPGRADE = ["litellm"]


def run(cmd, **kwargs):
    print(f"  → {' '.join(str(c) for c in cmd)}")
    subprocess.check_call(cmd, **kwargs)


def main():
    print("PV D-A-CH Installer\n")

    # 1. venv anlegen (--system-site-packages: globale Pakete mitnutzen)
    if not VENV.exists():
        print("venv anlegen …")
        run([sys.executable, "-m", "venv", "--system-site-packages", str(VENV)])
    else:
        print("venv existiert bereits.")

    pip = str(VENV / "bin" / "pip")

    # 2. pip selbst aktualisieren
    print("\npip aktualisieren …")
    run([pip, "install", "--upgrade", "pip", "--quiet"])

    # 3. Requirements installieren (neue Pakete + fehlende)
    print("\nDependencies installieren …")
    run([pip, "install", "-r", str(REQ), "--quiet"])

    # 4. Immer-Update-Pakete upgraden
    print(f"\nUpgrade: {', '.join(ALWAYS_UPGRADE)} …")
    run([pip, "install", "--upgrade", *ALWAYS_UPGRADE, "--quiet"])

    # 5. Headless-QGIS-Home für Container-Mounts vorbereiten
    QGIS_HOME.mkdir(parents=True, exist_ok=True)
    print(f"\nQGIS Home bereit: {QGIS_HOME}")

    print("\n✔ Fertig. Starten mit:")
    print(f"  python3 PV_D-A-CH.py --help")


if __name__ == "__main__":
    main()
