# PV D-A-CH – Missionsdossier
*Letzte Aktualisierung: 2026-03-15d (Rafael + Claude Code)*

## A. SOLLZUSTAND
Ein eigenständiges Python-Skript (inkl. venv-Dependencies), das per Argument eine PLZ annimmt, dann:
1. alle relevanten Adress-/Gebäudedaten aus der OSM/Overpass API lädt,
2. Satelliten-/Luftbilder pro Adresse beschafft (via PyQGIS oder Direct Tile Download),
3. sequenziell Vision-Toolcalls (LiteLLM) für Dach-/PV-/Schatten-Analyse ausführt,
4. und die Ergebnisse strukturiert in MariaDB schreibt (keine Dubletten, Upserts).

## B. Health Check & UI

**Projekt-Typ**: CLI-Tool (kein Agent-Projekt – Agenten werden nur zum Bauen eingesetzt)

**Implementierung**: Python (mit `requests` für OSM/Imagery, `liteLLM` für Vision-Toolcalls, `sqlalchemy` für DB-Zugriff, `pillow` für Bildverarbeitung, `tomli` für Config)

Zu Beginn prüft das Skript die DB-Verbindung (gemäß `.env`). Klappt das, zeigt es einen grünen ✔️ und legt – falls noch nicht vorhanden – die Basistabelle `pv_dach` an.

### CLI-Argumente
- **Ohne Argumente**: zeigt Statistiken (Anzahl Adresspunkte, Fertig vs. offen) und arbeitet die komplette Queue A→Z ab.
- `--country <AT|DE|CH>`: Pflicht bei Import – filtert Overpass-Abfrage auf das jeweilige Land (ISO3166-1).
- **CLI ist dominant**: CLI-Argumente überschreiben Config-Defaults aus `PV_D-A-CH.toml`.
- `--plz "20095, 200*, 20000-20999"`: PLZ-Filter. Einzeln, Wildcard `*`, Ranges, komma-getrennt, Mix möglich. **Pflicht** bei `--street`, `--housenumbers`, `--osm-only`, `--source`. Optional bei `--export`, `--stats-only` und ohne Argumente.
- `--export [--plz <xxxx>] [--country <XX>]`: liefert CSV mit den relevanten Feldern (entweder global oder gefiltert nach PLZ/Land).
- `--stats-only`: nur Statusbericht ohne Verarbeitung.
- `--osm-only`: führt nur den OSM-Import aus (kein Imagery/Vision), ideal für schnelle Tests.
- `--yard`: speichert zusätzlich den jeweiligen Satellitenbild-Ausschnitt als BLOB in MariaDB.
- `--limit <n>`: Anzahl Datensätze pro Durchlauf. Default aus `PV_D-A-CH.toml` (`limit = 5`). `--limit 0` hebt das Limit auf (alle Datensätze). CLI überschreibt Config.
- `--street "hügel*, langgasse"`: Filter auf Straßennamen. Wildcard `*`, case insensitive, komma-getrennt. Default: alle.
- `--housenumbers "1-3, 6"`: Filter auf Hausnummern. Ranges (`1-3`) und Einzelnummern (`6`), komma-getrennt. Suffixe (a, b, c...) werden immer inkludiert (REGEXP `^num([^0-9]|$)`). Default: alle.
- `--verbose`: Volle Debug-Ausgabe auf stdout (alle Schritte, SQL, Overpass-Queries, Vision-Ergebnisse).
- `--picsonly`: Nur Bilder rendern/speichern, kein Vision-API-Call. Nimmt alle Adressen (kein Status-Filter).
- `--noosm`: Overpass-Import überspringen, direkt in Vision-Pipeline.
- `--interactive`: Interaktiver Modus mit User-in-the-Loop. Zeigt jedes Bild via `xdg-open`, User kann `[ENTER]` next, `[t]` take als Referenz-Example, `[tn]` take als Negativ-Example. Vor dem Loop: Sportplatz-Kalibrierung (Schritt 0). Getakte Examples werden ab sofort als Referenz mitgeschickt.
- `--source <qgis|direct>`: Bildquelle wählen:
  - `qgis` = PyQGIS-Rendering im QGIS-Container (WMS/WMTS, Layer-Overlay, Zwei-Bilder-Strategie). **Default wenn QGIS verfügbar.**
  - `direct` = Direct Tile Download per requests + Pillow (Fallback ohne QGIS).
  - **Auto-Detection**: Skript prüft ob `qgis_process`, `podman`/`docker` mit QGIS-Container vorhanden → qgis wenn gefunden, sonst direct.

## C. Dependencies
- **MariaDB/MySQL** mit Zugang auf die `pv_dach`-DB (Schema wird automatisch erweitert).
- **Python 3.11+** samt `venv` mit Packages: `requests`, `pillow`, `litellm`, `sqlalchemy`, `pymysql`, `python-dotenv`, `tomli`.
- **QGIS 4.x** im Podman/Docker-Container (optional, für `--source qgis`). Ohne QGIS: Fallback auf Direct Tiles.

## D. Artefakte, Dateien & Libraries
- `PV_D-A-CH.py`: Hauptskript (CLI).
- `.PV_D-A-CHenv`: enthält DB-Credentials + API-Tokens für Vision/LiteLLM (GEMINI_API_KEY, OPENAI_API_KEY, ANTHROPIC_API_KEY, etc.). Wird automatisch bei Vision-Pipeline geladen.
- `PV_D-A-CH.toml`: **Zentrale Config-Datei** – steuert das gesamte Verhalten config-driven:

  **Globale Einstellungen:**
  - `limit = 5` – Datensätze pro Durchlauf (Default). `0` = kein Limit. CLI `--limit` überschreibt.
  - `plz_sleep = 0` – Pause in Sekunden zwischen PLZ-Schleifen bei Wildcard/Range-Expansion (0 = keine Pause).

  **`[osm]` – OSM-Import-Steuerung:**
  - `extra_tags` (komma-getrennt) – Zusätzliche OSM-Tags die importiert werden. Doppelpunkte werden zu Unterstrichen: `building:levels` → DB-Spalte `building_levels`. Spalten werden automatisch angelegt (VARCHAR 255).
  - `include_in_vision` (bool, Default false) – Wenn `true`, werden die extra_tags als Kontext an den Vision-Call mitgeschickt (z.B. "building: residential, roof_shape: gabled").

  **`[imagery]` – Bildparameter:**
  - `zoom`, `bbox_radius_m`, `image_size`, `tile_request_timeout`, `tile_rate_limit`
  - `overlay` (bool, Default true) – Gebäudepolygon + Hausnummer ins Satellitenbild zeichnen (rote Umrandung, 20% Opacity Fill)
  - `double` (bool, Default true, nur wenn overlay=true) – Zwei Bilder nebeneinander: Overlay links, Clean rechts
  - `savepic` (bool, Default true) – Datenblatt als JPG speichern: Sat-Bild oben, weiße Fläche unten mit allen Daten (OSM, Vision-Ergebnisse, Certainty-Werte). Dateiname: `PLZ_Strasse_Hausnummer.jpg`. Dynamische Font-Größe (16→8px) für optimale Textpassung.
  - `crop` (bool, Default true) – 1:1 Crop des Gebäudes auf weißer 768x768 Leinwand. Braucht Gebäudepolygon (kein Polygon → kein Crop, kein Fehler). NICHT skaliert.
  - `calibration` (bool, Default true) – Sportplatz-Kalibrierbild (DIN 105x68m) als Maßstab-Referenz mitschicken.
  - **Validierung**: `REQUIRED: (PLAIN | OVERLAY) | PERMITTED: (CALIBRATION)` – Mindestens plain oder overlay muss aktiv sein.

  **`[vision]` – Vision-Pipeline:**
  - `model` + `fallback_models` – Aktuell: Claude Sonnet als Primary
  - `max_retries`, `request_timeout`, `batch_size`
  - `include_certainty` (bool) – Erzeugt pro Frage eine zusätzliche `_certainty`-Spalte (FLOAT 0.0-1.0)
  - `store_image_blob` (bool, Default false)
  - `system_instruction` – Systemanweisung für das Vision-Modell

  **`[vision.prompts]` – Prompt-Bausteine (keine hardcoded Prompts im Python):**
  - `double_image`, `single_overlay`, `single_clean` – Bildbeschreibungs-Templates
  - `scale_hint` – Maßstab-Hinweis mit Platzhaltern `{scale}`, `{img_size}`
  - `calibration_hint` – Kalibrierbild-Beschreibung mit `{ref_label}`, `{ref_dimensions}`, `{ref_area_sqm}`, `{ref_din}`
  - `crop_hint` – Crop-Beschreibung mit `{crop_w}`, `{crop_h}`

  **`[vision.roof_slope_multiplier]` – Dachneigung-Korrektur:**
  - Multiplikatoren pro Dachtyp: `flat=1.00`, `satteldach=1.15`, `walmdach=1.12`, etc.
  - Vision sieht projizierte Grundfläche, tatsächliche Dachfläche = `projiziert * multiplikator`
  - `default = 1.10` für unbekannte Dachtypen

  **`[vision.questions]` – Fragenkatalog (Herzstück):**

    ```toml
    key = { type = "float|int|bool|string", question = "Anweisung an das Modell." }
    ```

    **Was passiert pro Eintrag (3 Funktionen):**
    1. **Prompt**: Skript baut den Prompt dynamisch zusammen. Pro Frage: `"key (type): question"`.
    2. **JSON-Antwort**: Modell liefert JSON mit allen Keys. Z.B. `{"roof_area_total_sqm": 85.0, ...}`
    3. **DB-Spalte**: Auto-Migration beim Start. Typ-Mapping: `float`→FLOAT, `int`→INT, `bool`→TINYINT(1), `string`→VARCHAR(255).

    Bei `include_certainty = true`: Jede Frage erzeugt **2 Spalten** (Antwort + `_certainty`).

    **Neue Frage hinzufügen = eine Zeile in der Config. Kein Code-Touch.**

  **`[export]`:**
  - `exclude_columns` – Spalten die beim CSV-Export ausgelassen werden

- `map_sources.toml`: **Kartenquellen-Registry** – bestimmt welche Satellitenbilder pro Region verwendet werden:
  - **Lookup-Reihenfolge**: PLZ exakt → PLZ Wildcard (längster Prefix gewinnt) → Land → Default
  - **Wildcards**: `[plz."75*"]` matcht alle PLZs 75000-75999 (z.B. ganz BaWü-Süd)
  - Default: ESRI World Imagery (kostenlos, weltweit)
  - Pro Land: `[land.AT]` basemap.at, `[land.CH]` swisstopo
  - Pro PLZ/Region: `[plz."75*"]` → LGL Baden-Württemberg DOP 20cm
  - Typen: `xyz` (Tile-Server), `wms` (Web Map Service), `wmts`
- `calibration.py`: Sportplatz-Kalibrierung – findet nächsten DIN-Fußballplatz (105x68m) via Overpass, holt Sat-Bild von gleicher Kartenquelle, annotiert mit Skalierungslinien. Modul: `from calibration import get_calibration`.
- `examples/cases.toml`: Referenz-Examples (PV-positiv/negativ) pro Kartenquelle. Werden im `--interactive` Modus gesammelt.
- `maps/`: Referenzbilder (Kalibrierung + Examples). Blobs 1:1 ohne Bearbeitung.
- `install.py`: Python-Installer – venv anlegen/updaten, `--system-site-packages`, litellm immer upgraden
- `skills/map-sources-finder/SKILL.md`: Agent-Skill zum Finden und Eintragen der besten Kartenquelle pro Region
- `requirements.txt`: Python-Dependencies

## E. Peripherie
- Tabelle `pv_dach` in MariaDB. Wird beim ersten Start automatisch angelegt.
- **Hardcoded Pflichtspalten**: `country`, `plz`, `address_id`, `street`, `housenumber`, `city`, `lat`, `lon`, `geometry`, `osm_timestamp`, `osm_element_timestamp`, `vision_timestamp`, `imagery_timestamp`, `status`, `sat_image_blob`.
- **`geometry`** (TEXT): Gebäudepolygon als WKT (`POLYGON((...))`) – bei Adress-Ways direkt aus Overpass, bei Adress-Nodes per Point-in-Polygon aus separat geholten `way["building"]`-Elementen zugeordnet.
- **`osm_element_timestamp`** (DATETIME): Wann das Element in OSM zuletzt bearbeitet wurde (aus `out geom meta;`).
- **`imagery_timestamp`** (DATETIME): Wann das Satellitenbild geholt wurde.
- **`status`** (INT): `0` = Node mit PiP-Polygon, `1` = Way (vollständig), `2` = Vision-Call erledigt.
- UniqueConstraint: `(country, plz, address_id)` – ermöglicht gleiche PLZ in verschiedenen Ländern.
- **Import-Logik (Dedup)**: Nodes ohne Polygon → skip. DB-Lookup auf `plz + street + housenumber`. Bestehender Status >= neuer → skip. Way (1) überschreibt Node (0). Vision-fertig (2) wird nie überschrieben.
- **OSM-Spalten** (automatisch aus `[osm].extra_tags` in `PV_D-A-CH.toml`):
  - Jeder Tag wird als VARCHAR(255) angelegt. `building:levels` → `building_levels`.
  - Auto-Migration: Neuer Tag in Config → Spalte wird automatisch angelegt.
- **Vision-Spalten** (automatisch aus `[vision.questions]` in `PV_D-A-CH.toml`):
  - Jede Frage erzeugt 1-2 Spalten: Antwort + optional `_certainty` (FLOAT)
  - Auto-Migration: Neue Frage in Config → Spalte wird automatisch angelegt.
  - Nur `ADD COLUMN`, niemals `DROP` oder `MODIFY`
  - Typ-Mapping: `float`→FLOAT, `int`→INT, `bool`→TINYINT(1), `string`→VARCHAR(255)
- **Berechnete Felder** (vom Skript, nicht von KI):
  - `potential_kwp` (FLOAT) – `potential_module_count × 430W / 1000`
  - `roof_area_corrected_sqm` (FLOAT) – Dachfläche × Dachneigung-Multiplikator
  - `roof_area_usable_corrected_sqm` (FLOAT) – Nutzfläche × Dachneigung-Multiplikator
  - `potential_module_count_corrected` (INT) – Module auf korrigierter Nutzfläche
  - `potential_kwp_corrected` (FLOAT) – kWp auf korrigierter Modulanzahl
- **Prinzip**: DB-Schema ergibt sich vollständig aus den zwei TOML-Dateien. Kein manuelles Schema-Management.

## F. Research & Ergebnisse

### Abgeschlossene Research ✅

- **Sat-Karten**: ESRI World Imagery als Default (30cm, kostenlos). Landesämter-WMS für höhere Aktualität und Auflösung (20cm, jährlich aktualisiert). AT: basemap.at. CH: swisstopo. DE: pro Bundesland verschieden.
- **Vision-Modelle**: Gemini Flash als Primary ($0.50/1M Input, ~$150/100k Adressen). GPT-4o mini als Budget ($0.15/1M, ~$35/100k). Claude Haiku als Fallback ($1/1M, ~$500/100k).
- **Proof-of-Concept**: Testbild Stephansdom Wien (ESRI Zoom 19, 768x768px) durch Vision-Modell analysiert → Dachflächen, PV-Potenzial, Verschattung, Ausrichtung alles erkennbar. Auflösung bestätigt als "sehr gut geeignet".
- **QGIS Container**: Podman-Setup dokumentiert (RESSOURCES/QGIS_PODMAN_SETUP.md), QGIS 3.99/4.0-Preview, PyQGIS headless funktioniert. Volume-Mounts für HOME/OAuth-Cache nötig (SSL/Auth-Fix).
- **Bildquellen-Strategie**: Zwei-Bilder-Ansatz (Bild 1: Sat + Gebäudepolygon-Overlay + Hausnummer, Bild 2: Sat clean für Vision-KI). Nebeneinander als Composite. PyQGIS als Default, Direct Tiles (Pillow) als Alternative.
- **Aktualität der Sat-Bilder**: Wichtigstes Kriterium bei Bildquelle. Landesämter-WMS liefern die aktuellsten Daten (< 1 Jahr). ESRI/Google oft 1-3 Jahre alt.
- **Gebäudepolygone**: Overpass-Query holt `way["building"]` zusätzlich zu Adress-Nodes/Ways. Adress-Nodes bekommen ihr Gebäudepolygon per Ray-Casting Point-in-Polygon zugeordnet. So haben auch Adressen die nur als Punkt (Node) in OSM stehen ein Polygon für Overlay & Flächenschätzung.
- **PLZ-Wildcard-Expansion**: `75*` → 75000-75999 (DE, 5-stellig), 7500-7599 (AT/CH, 4-stellig). Länderabhängige PLZ-Länge: `PLZ_LENGTH = {"DE": 5, "AT": 4, "CH": 4}`.
- **OSM-Datenmodell**: Nodes = Punkte (Adressen, POIs), Ways = Polygone (Gebäudeumrisse). Manche Adressen haben beides (Node + Way) → Import-Logik dedupliziert: Way gewinnt, Müll-Nodes (Briefkästen, Eingänge, Nodes ohne Polygon) werden übersprungen.
- **Vision-Genauigkeit (Benchmark)**: Gemini Flash schätzte WFS 1 Keltern auf 240 m² Dachfläche. QGIS-Sketcher-Messung ergab ~230 m². Abweichung ~4%.
- **Haiku vs Sonnet**: Haiku extrem inkonsistent (185 vs 385 m² für dasselbe Gebäude bei erneutem Call). Sonnet deutlich stabiler (280 vs 320 m²). → Sonnet als Primary gewählt.
- **Kalibrierung mit Sportplätzen**: DIN-Fußballfeld (105x68m) als Maßstab-Referenz. Gibt's in jedem Dorf, Größe fix, Linien+Mittelkreis im Sat-Bild eindeutig. Schönram-Sportplatz (47.9407, 12.6985) passt perfekt in 120x120m Frame.
- **Dachneigung-Korrektur**: Vision sieht projizierte Grundfläche (Draufsicht). Tatsächliche Dachfläche bei Schrägdächern größer: `fläche_real = fläche_projiziert / cos(neigung)`. Satteldach +15%, Walmdach +12%, Flachdach ±0%.
- **Few-Shot Visual Prompting**: Referenzbilder von derselben Kartenquelle (gleiche Farben, Auflösung) verbessern die Vision-Erkennung. 4 Examples: 1× Sportplatz (Maßstab), 2× PV-positiv, 1× PV-negativ.

### Ideen & Weiteres
- Eigene hochauflösende kostenlose Bilder aus QGIS verwenden statt Satelliten-Imagery → **Umgesetzt als Option B (PyQGIS)**
  - **Bild 1**: Overlay mit Haus-Objekten & Dach-Konturen (Visualisierung für User)
  - **Bild 2**: Plain Raster ohne Overlays (saubere Grundlage für Vision-Auswertung)
- **Auflösungs-Optimierung** (M4): Wenn 4×4 Grid-Ergebnisse stimmen, testen ab wann Qualität kippt bei kleineren Bildern → Tokens+Kosten sparen

### Vision-Prompt (vollständig aus TOML, keine hardcoded Prompts)
Der Prompt wird zur Laufzeit aus `PV_D-A-CH.toml` zusammengebaut:
1. `system_instruction` als Systemanweisung
2. Bildbeschreibung aus `[vision.prompts]`: `double_image`, `single_overlay`, oder `single_clean` je nach Imagery-Config
3. `scale_hint` mit Maßstab-Info (Platzhalter `{scale}`, `{img_size}`)
4. Optional: `calibration_hint` wenn Kalibrierbild vorhanden
5. Optional: `crop_hint` wenn Gebäude-Crop erstellt wurde
6. Jede Frage aus `[vision.questions]` als Bullet-Point: `"key (type): question"`
7. Aus allen Fragen das erwartete JSON-Schema generieren
8. Wenn `include_certainty = true`: Für jedes Feld zusätzlich `<feld>_certainty` (0.0-1.0) verlangen
9. Wenn `[osm].include_in_vision = true`: Bekannte OSM-Daten als Kontext anhängen

**Vorteil**: Neue Frage in Config → automatisch im Prompt + neue DB-Spalte. Kein Code-Touch. Alle Prompt-Texte änderbar ohne Python anzufassen.

## G. Infrastruktur

| Komponente | Status | Details |
|---|---|---|
| **MariaDB** | ✅ Live | `127.0.0.1:3306`, User `PVDACH`, DB `PVDACH` |
| **QGIS Container** | ✅ Läuft | Podman, `docker.io/qgis/qgis:latest`, QGIS 3.99/4.0-Preview |
| **API-Keys** | ✅ Hinterlegt | In `.PV_D-A-CHenv` (Gemini, OpenAI, Anthropic) |
| **Test-Daten** | ✅ Geladen | 3295 Adressen, PLZ 75210 Keltern (DE) |
| **Produktionsordner** | `~/safrano9999/PV_D-A-CH/` | Enthält PV_D-A-CH.py, .env, venv, map_sources.toml |

## Z. Vom Architect ausgefüllt (📐 2026-03-14)

### Entscheidungen

- [x] **Single oder Multi-Agent?** → Kein Agent-Projekt. Eigenständiges Python-CLI-Tool.
- [x] **Blackbox Vision Research abgeschlossen?** → ✅ PoC erfolgreich. Gemini Flash Primary, GPT-4o mini Budget, Haiku Fallback.
- [x] **Datenquellen erreichbar & getestet?** → ✅ OSM/Overpass frei. ESRI Tiles getestet. WMS-Endpunkte recherchiert.
- [x] **DB-Setup fertig?** → ✅ MariaDB live, Schema angelegt, Testdaten geladen.
- [x] **Worker-Agent Strategie geklärt?** → Ein Coder-Agent (Claude Code) baut das Skript.
- [x] **Gibt es Milestones / Phasen?** → Ja, siehe unten.
- [x] **Bildquelle?** → PyQGIS (Default) + Direct Tiles (Fallback). Auto-Detection. `--source` CLI-Argument.
- [x] **Kartenquellen-Config?** → Eigene `map_sources.toml` mit PLZ → Land → Default Lookup. Agent-Skill für Quellensuche.
- [x] **API-Keys?** → Hinterlegt in `.PV_D-A-CHenv`.
- [x] **Aktualität Sat-Bilder?** → Landesämter-WMS bevorzugt (aktuellste Bilder). Konfigurierbar pro PLZ in `map_sources.toml`.

### Milestones

#### M0 – Fundament 🏗️ ✅
- DB-Schema, CLI-Argumente, Healthcheck, Stats
- **Erledigt**: 2026-03-14

#### M1 – OSM-Import 🗺️ ✅
- Overpass-API, Upsert-Logik, `--country` Filter
- **Erledigt**: 2026-03-14 (inkl. Country-Fix + Export)

#### M2 – Vision-Pipeline 👁️ ✅
- Config-driven Vision-System (`PV_D-A-CH.toml` steuert alles)
- Config-driven OSM extra_tags (`[osm].extra_tags`)
- `map_sources.toml` mit Wildcard-Support (`75*` → BaWü)
- `--source qgis|direct` mit Auto-Detection
- Bild-Beschaffung: Direct Tiles + WMS + QGIS Container
- LiteLLM Vision-Toolcall: Bild → dynamischer Prompt → JSON → DB-Update
- Auto-Migration: Neue Frage/Tag in Config → DB-Spalte automatisch
- `--limit <n>` (Default aus Config, CLI überschreibt)
- `install.py` Python-Installer (venv, system-site-packages, litellm upgrade)
- Auto-venv-Aktivierung im Hauptskript
- **Gebäudepolygon-System**: Overpass holt `way["building"]`, Point-in-Polygon-Matching für Adress-Nodes, WKT in DB
- **Overlay-System**: Gebäudepolygon (rot, 20% Opacity) + Hausnummer ins Sat-Bild. Double-Modus: Overlay links, Clean rechts
- **Datenblatt (savepic)**: JPG mit Sat-Bild oben + weißem Datenpanel unten (OSM-Daten, Vision-Ergebnisse, Certainty). Dynamische Font-Größe
- **PLZ-Wildcard-Expansion**: `75*` expandiert länderspezifisch (DE=5, AT/CH=4 Stellen). `plz_sleep` Config für Pausen
- **Neue CLI-Flags**: `--verbose`, `--picsonly`, `--noosm`
- **Hausnummer-Filter**: REGEXP statt LIKE (1 matcht nicht 10/11, aber 1a/1b/1/2)
- **Erledigt**: 2026-03-15

#### M2.5 – Kalibrierung, Crop, Interactive, Dachneigung 🔧 ✅
- **Alle Prompts in TOML**: `[vision.prompts]` – keine hardcoded Prompt-Texte im Python
- **Sportplatz-Kalibrierung**: `calibration.py` findet DIN-Fußballfeld (105x68m), annotiert es, schickt als Referenz mit
- **Gebäude-Crop**: 1:1 Crop auf weißer 768x768 Leinwand (kein Resize/Interpolation), nur bei Polygon
- **Dachneigung-Korrektur**: `[vision.roof_slope_multiplier]` – projizierte → tatsächliche Fläche. Neue DB-Spalten: `roof_area_corrected_sqm`, `roof_area_usable_corrected_sqm`, `potential_module_count_corrected`, `potential_kwp_corrected`
- **Neue Vision-Frage**: `roof_type` (flat, satteldach, pultdach, walmdach, mansarddach, satteldach_steil)
- **Interactive Mode** (`--interactive`): Bild via `xdg-open` anzeigen, take/skip für Referenz-Examples, Sportplatz-Kalibrierung vor Loop
- **Referenz-Examples**: `maps/` + `examples/cases.toml`, on-the-fly gesammelt, pro Kartenquelle
- **Alphabetische Sortierung**: Adressen werden nach Straße+Hausnummer sortiert verarbeitet
- **Multi-Image Vision**: Hauptbild + Kalibrierbild + Crop + Examples in einem Call
- **Imagery-Validierung**: `REQUIRED: (PLAIN | OVERLAY) | PERMITTED: (CALIBRATION)`
- **Modell-Wechsel**: Haiku → Sonnet (deutlich konsistentere Flächenschätzungen)
- **Erledigt**: 2026-03-15

#### M3 – Queue & Massenverarbeitung 🔄
- Ohne Argumente: alle PLZs A→Z abarbeiten (Queue-Logik)
- Rate-Limiting, Retry, sauberes Logging
- `--yard` speichert Satellitenbilder als BLOB
- **Ergebnis**: Skript kann autonom laufen

#### M4 – Export & Polish 📊
- Statistiken hübsch aufbereitet
- Error-Handling, Edge-Cases, Doku
- Auflösungs-Optimierung (kleinstmögliches Bild bei gleichbleibender Accuracy)
- **Ergebnis**: Production-ready CLI-Tool

### Status
→ **M0 + M1 + M2 + M2.5 erledigt ✅**
→ **Import-Logik**: Status-System (0/1/2), Dedup (Way > Node), Müll-Nodes rausfiltern, OSM-Timestamps (`out geom meta;`)
→ **Vision**: Sonnet Primary, Kalibrierung + Crop + Examples als Multi-Image, Dachneigung-Korrektur
→ **M3 als nächstes.**