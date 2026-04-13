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
- Schema wird automatisch beim ersten Start von `PV_D-A-CH.py` angelegt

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
- DB-Backend (`DB_BACKEND=mysql` oder `DB_BACKEND=postgres`)
- DB-Credentials (`DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASSWORD`, `DB_NAME`)
- Vision-API-Keys (VISION_API_TOKEN etc.)

Startpunkt:
```bash
cp .PV_D-A-CHenv.example .PV_D-A-CHenv
```

LiteLLM-Modi:
- Lokal per Python-Paket: `litellm` wird über `install.py` installiert, wenn keine OpenAI-kompatible URL gesetzt ist.
- Remote per HTTP: `OPENAI_API_BASE` setzen. Dann überspringt `install.py` die `litellm`-Installation und Vision-Calls laufen über `/chat/completions`.

`install.py` fragt interaktiv nach:
- `DB_BACKEND` (`mysql` oder `postgres`)
- DB-Zugangsdaten
- LiteLLM-Modus (`local` oder `http`)
- Bearer/API-Key bei HTTP-Modus
- Default-Vision-Modell

Wenn `.PV_D-A-CHenv` fehlt, wird sie dabei automatisch erzeugt. Danach initialisiert der Installer direkt Tabellen und fehlende Spalten.

### 6. Config-Files
- `PV_D-A-CH.toml` – Vision-Parameter, Thresholds, Rate-Limits
- `map_sources.toml` – Kartenquellen pro PLZ/Land/Default
