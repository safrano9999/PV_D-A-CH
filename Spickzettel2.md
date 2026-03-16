# PV D-A-CH WebUI Spickzettel

Flask + Jinja2, direkt an MariaDB angebunden.
Alle Schalter als Switches (nicht Checkboxen), wie bei Go-Apps.

## Vier Reiter

### 1. OSM (Import)
- Muss zuerst laufen, Voraussetzung für Generate
- PLZ + Country eingeben, Import starten
- **plz_sleep** Slider (Pause zwischen PLZ-Schleifen bei Wildcard-Crawls)
- **extra_tags** als dynamische Liste mit Switches:
  - Jeder Tag (building, building:levels, roof:shape, roof:orientation) als Switch an/aus
  - Pro Tag: Switch `include_in_vision` (ob der Wert als Kontext an Vision geht)
  - Hinzufügen-Button für neue Tags
  - Schreibt in TOML

### 2. Generate (zentrale Pipeline)
- **Erst aktiv wenn OSM Daten da sind** für gewählte PLZ/Country (sonst ausgegraut)

**Filter + Adress-Auswahl:**
- Country Dropdown, PLZ, Strasse, Hausnummern (leer = alles, * = alles)
- Checkbox-Liste mit Alle/Keine/Invertieren
- Sortierung ab kleinster PLZ

**Karten-Dropdown:**
- Gefüttert aus map_sources.toml
- Bester Match für PLZ/Country (Wildcard-Logik aus get_map_source())
- Manuell andere Quelle wählbar

**Drei Schichten (unabhängig schaltbar):**

1. **OSM** (Switch) — Daten importieren
2. **Imagery** (Switch) — Bilder holen
   - Blob speichern (Switch, default an, Ref erzwingt es)
   - Crop-Blob speichern (Checkbox)
   - Overlay-Blob speichern (Checkbox)
   - Separate Blob-Spalten in DB
3. **Vision** (Switch) — LiteLLM Call
   - Wenn aus -> Vision-Reiter wird ausgegraut

**Steuerung:**
- **limit** — Anzahl Datensätze pro Run (Textfeld)
- **rescan** (Switch) — das was angehakt ist neu machen, überschreiben. Was nicht angehakt ist bleibt unangetastet (nicht löschen!)
- **auto** (Switch) — Pipeline läuft durch ohne manuelles Klicken
- **sleep** (Slider, logarithmisch 0-120s) — zentraler Pause-Regler, gilt für alles (Imagery + Vision)
- **Modell** (Dropdown)

**Review-Flow (wenn nicht auto):**
- Vision-Ergebnisse als editierbare Felder neben dem Bild (eine Box pro DB-Spalte)
- Direkt änderbar bevor es in die DB geht
- Switch **"Use as Ref"** -> setzt `is_reference`, Adresse ab nächstem Call als Referenz
- Switch **"Trusted"** -> Bool in DB, "geprüft und korrekt" (unabhängig ob editiert)
- Referenzen hot-reload: neue Ref sofort aktiv, kein Neustart

**Auto-Modus:**
- Ergebnisse werden live ins WebUI gestreamt
- Man guckt zu

**Bootstrap-Strategie:**
- Erst mit starkem Modell (Opus/Codex) saubere Referenzen aufbauen
- Trusted + Use as Ref setzen
- Dann mit günstigerem Modell (Haiku) weiterlaufen

**Timestamp-Logik:**
- `osm_element_timestamp > imagery_timestamp` -> Bild veraltet
- `osm_element_timestamp > vision_timestamp` -> Vision veraltet
- NULL -> fehlt

### 3. View/Export
- Filter + Checkbox-Liste (gleiche Komponente wie Generate)
- 3 verschachtelte Listen: Land -> PLZ -> Strasse -> Datensätze
- Blob-Bilder anzeigen (Crop, Overlay aus MariaDB)
- Detail-Ansicht pro Datensatz
- Export (CSV)

### 4. Vision (Einstellungen)
- **Wird ausgegraut wenn Vision-Switch bei Generate aus ist**

**Image-Switches (mind. eins an, Toggle-Logik):**
- **overlay** (Switch) <-> **plain** (Switch) — wenn letztes ausgeschaltet wird, springt das andere an
- **crop** (Switch)
- **calibration** — Status-Anzeiger: "Vorhanden" (grün) oder "Wird beim nächsten Start generiert" (gelb). Deaktivierbar.

**Fragen (aus vision_questions.toml):**
- Pro Frage:
  - **Switch** — aktiv/inaktiv
  - **Certainty Checkbox** — ob `_certainty` Spalte dazu
  - **Name** — editierbarer String, wird DB-Spaltenname + TOML-Key
  - **Type** — Dropdown: float/int/bool/string
  - **Fragetext** — der Prompt ans Modell
- **Hinzufügen-Button** für neue Fragen
- Schreibt in eigene `vision_questions.toml`

**Referenzen (unter den Fragen):**
- Alle Datensätze mit `is_reference = 1`
- Pro Ref: Switch an/aus (ob beim nächsten Call dabei)
- Crop-Bild als Thumbnail (Blob aus DB)
- Adresse als Label

**LiteLLM-Parameter:**
- max_retries, request_timeout, batch_size

**Imagery-Parameter:**
- zoom, edge, image_size

## Verbose-Panel
- Ganz unten, aufklappbar (Switch)
- Gilt für ganze Session (OSM + Generate zusammen)
- Zeigt stdout
- Copy-Button (alles kopieren)

## DB-Erweiterungen
- Status bleibt 0/1/2
- Neue Bool-Spalten:
  - `is_reference` — wird als Referenz beim Vision-Call mitgeschickt
  - `trusted` — manuell geprüft und für gut befunden
- Separate Blob-Spalten für Crop und Overlay

## Weggefallene CLI-Flags
- ~~noosm~~ (eigener Reiter)
- ~~fill~~ (Timestamp-Logik)
- ~~picsonly~~ (rescan mit nur Blob)
- ~~verbose~~ (aufklappbares Panel)
- ~~interactive~~ (WebUI ist immer interaktiv)

## Bestehende Funktionen (wiederverwendbar)

| Datei | Funktion | Zweck |
|---|---|---|
| shared.py | get_engine() | DB-Connection |
| shared.py | load_config() | TOML Config laden |
| shared.py | load_map_sources() | Kartenquellen |
| shared.py | get_map_source() | PLZ -> Karte (Wildcard-Match) |
| db.py | build_table() | Schema |
| db.py | ensure_schema() | Migration |
| db.py | write_vision_result() | Ergebnis in DB |
| db.py | show_stats() | Statistiken |
| db.py | export_csv() | CSV-Export |
| cli.py | build_filter_clause() | Filter-Logik |
| interactive.py | load_calibration_image() | Kalibrierung laden |
| interactive.py | load_reference_images() | Referenzen laden |
| imagery.py | fetch_image_direct_clean() | Satellitenbild |
| imagery.py | draw_overlay() | Gebäude markieren |
| imagery.py | crop_building() | 1:1 Crop |
| imagery.py | compose_grid() | Multi-Panel Bild |
| vision.py | analyze_image_vision() | LLM-Call |
| vision.py | apply_roof_slope_correction() | Dachneigung-Korrektur |
