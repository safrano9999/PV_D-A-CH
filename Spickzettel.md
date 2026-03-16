# PV D-A-CH Spickzettel

## Module

| Datei | Zweck | Zeilen |
|---|---|---|
| `PV_D-A-CH.py` | Orchestrator, main(), run_vision_pipeline() | ~410 |
| `cli.py` | Argparse, PLZ-Filter, Wildcard-Expansion | |
| `db.py` | Schema, Migration, Vision-Write, Stats, CSV-Export | |
| `imagery.py` | Tiles, WMS, Overlay, Crop, Grid, Datenblatt | |
| `interactive.py` | Kalibrierung, Referenzen, Review-Dialog | |
| `osm.py` | Overpass-Fetch, Import, Polygon-Matching | |
| `shared.py` | Globals (VERBOSE, PROVIDER_KEYS), Config, Map-Sources | |
| `vision.py` | Prompt-Bau, LiteLLM-Call, Roof-Slope-Correction | |

## Quickstart

```bash
# OSM-Import + Vision (Standard)
python3 PV_D-A-CH.py --plz 83367 --country DE

# Interaktiv mit Kalibrierung
python3 PV_D-A-CH.py --plz 83367 --country DE --interactive --verbose

# Ohne OSM (nur Vision auf bestehende DB-Daten)
python3 PV_D-A-CH.py --plz 83367 --country DE --noosm

# Nur Bilder, kein Vision-Call
python3 PV_D-A-CH.py --plz 83367 --country DE --picsonly

# Export
python3 PV_D-A-CH.py --export --plz 83367 --country DE
```

## Config (PV_D-A-CH.toml)

- `limit = 5` — Anzahl Adressen pro Run (0 = alle)
- `model = "anthropic/claude-haiku-4-5"` — Vision-Modell
- `edge = 180` — Bildausschnitt in Metern
- `image_size = 768` — Bildgröße in Pixeln
- `overlay = true` — Gebäudepolygon + Hausnummer
- `crop = true` — 1:1 Crop des Gebäudes
- `calibration = true` — Sportplatz-Kalibrierbild
- `savepic = true` — Datenblatt als JPG in `output/`
- `include_certainty = true` — Certainty-Werte pro Feld

## Grid-Kacheln (Vision-Bild)

Alle Panels als nummerierte Kacheln in einem Bild an LLM geschickt:

| Nr | Panel | Quelle |
|---|---|---|
| 1 | Plain (Satellitenbild) | fetch_image_direct_clean() |
| 2 | Overlay (Gebäude markiert) | draw_overlay() |
| 3 | Sportplatz (Kalibrierung) | calibration.toml |
| 4+ | Referenzbilder | references.toml |
| letztes | Crop (1:1) | crop_building() |

## Interactive-Modus

1. `--interactive` Flag
2. Kalibrierung vor der Schleife (Sportplatz wählen)
3. Pro Adresse: Datenblatt wird angezeigt
4. `[ENTER]` continue = Vision-Ergebnis in DB, weiter
5. `[r]` reference = Crop als Referenzbild speichern + Prompt-Text eingeben, NICHT in DB, Pipeline startet von vorne mit neuer Referenz
6. Beim Restart: Referenz kommt als Kachel mit, Haus kommt nochmal (weil nicht in DB), ENTER drücken = fertig

## Referenzen & Kalibrierung

- `references.toml` — Referenzbilder mit Prompt-Text (z.B. bekannte Grundfläche)
- `calibration.toml` — Sportplatz-Kalibrierpunkt pro PLZ (mit edge + Kartenquelle)
- `references/` — Crop-Bilder der Referenzgebäude
- `calibration/` — Sportplatz-Bilder

## Roof Slope Correction

Vision sieht Dach von oben = projizierte Grundfläche. Multiplikator in Config:

| Dachtyp | Faktor |
|---|---|
| flat | 1.00 |
| pultdach | 1.03 |
| satteldach | 1.20 |
| satteldach_steil | 1.31 |
| walmdach | 1.12 |
| default | 1.10 |

Wird nach dem Vision-Call angewendet: `roof_area_total_sqm_corrected = roof_area_total_sqm * faktor`

## DB-Status

| Status | Bedeutung |
|---|---|
| 0 | Node (nur Punkt, kein Polygon) |
| 1 | Way (Polygon vorhanden, Vision offen) |
| 2 | Vision fertig |

## Output

- `output/{PLZ}_{Straße}_{Hausnummer}.jpg` — Datenblatt (Grid-Bild oben, Ergebnisse unten)
- Bildlegende mit allen Kachel-Nummern und Referenz-Texten
- Metadaten: Bildausschnitt, Zoom, Modell

## Bekannte Erkenntnisse

- Haiku schätzt Flächen besser mit Referenzgebäuden als mit reinem Sportplatz-Maßstab
- Zu viel Detail im Prompt (Pixel, Länge x Breite) verschlechtert das Ergebnis
- Modulzahlen in Referenzen erzeugen Bias auf die Flächenschätzung
- Simple Referenz (nur Grundfläche + Maße + PV-Status) liefert beste Ergebnisse (~243 m² vs. real 210 m² Grundfläche + 1.2 Dachfaktor = 252 m²)
