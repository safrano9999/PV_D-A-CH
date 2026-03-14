# PV D-A-CH – Setup-Hinweise

## Voraussetzungen

### 1. Python venv
```bash
cd ~/safrano9999/PV_D-A-CH/
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### 2. MariaDB
- Host: `127.0.0.1:3306`
- User/DB: siehe `.PV_D-A-CHenv`
- Schema wird automatisch beim ersten Start von `pv_dach.py` angelegt

### 3. QGIS Container (optional, für `--source qgis`)
- Image: `docker.io/qgis/qgis:latest`
- Setup-Dokumentation: `DOSSIER/PV_D-A-CH/RESSOURCES/QGIS_PODMAN_SETUP.md`
- Container muss mit Volume-Mount auf den Produktionsordner gestartet werden:
  ```
  -v /home/openclaw/safrano9999/PV_D-A-CH:/data:rw
  ```

### 4. Ordner-Berechtigungen
Der QGIS-Container läuft als `--user 1000` (ubuntu), der Produktionsordner gehört `openclaw` (UID 1001). Damit der Container Bilder in den Ordner schreiben kann:
```bash
chmod o+w ~/safrano9999/PV_D-A-CH/
```
**Gesetzt am 2026-03-14.**

### 5. Env-File
`.PV_D-A-CHenv` enthält:
- DB-Credentials (DB_HOST, DB_USER, DB_PASSWORD, DB_NAME)
- Vision-API-Keys (VISION_API_TOKEN etc.)

### 6. Config-Files
- `pv_dach.toml` – Vision-Parameter, Thresholds, Rate-Limits (wird in M2 erstellt)
- `map_sources.toml` – Kartenquellen pro PLZ/Land/Default
