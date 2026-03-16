# Spickzettel: Anstehende Integration ins Hauptskript

Regel: PV_D-A-CH.py und .toml werden NICHT angefasst bis explizit gewünscht.
Alles hier ist Planung für spätere, abgesprochene Umsetzung.

## 1. Kalibrierbild (calibration.py → PV_D-A-CH.py)

- `from calibration import get_calibration`
- Einmal pro Crawl-PLZ aufrufen (nicht pro Adresse!)
- NUR mitschicken wenn Kalibrierung erfolgreich (kein Pflichtfeld)
- Kein Bild → kein Fehler, Vision-Call läuft normal weiter

## 2. Alle Prompt-Texte in die TOML

Keine hardcoded Prompts im Python-Code. Alles konfigurierbar:

```toml
[vision]
system_instruction = """..."""

# Prompt-Bausteine mit Platzhaltern (werden vom Skript befüllt)
[vision.prompts]
double_image = "Das Bild besteht aus zwei Hälften. Links: Satellitenbild mit dem Zielgebäude rot umrandet und beschriftet. Rechts: dasselbe Gebiet ohne Markierung. Analysiere NUR das markierte Gebäude."
single_overlay = "Das Zielgebäude ist rot umrandet und beschriftet. Analysiere NUR dieses Gebäude."
single_clean = "Das Zielgebäude befindet sich in der Bildmitte."
scale_hint = "Bildausschnitt: {scale}x{scale} Meter bei {img_size}x{img_size} Pixeln."
calibration_hint = "Das Referenzbild zeigt ein {ref_label} ({ref_dimensions}, {ref_area_sqm} m², {ref_din}). Nutze es zur Maßstab-Einschätzung."
crop_hint = "Der Crop zeigt {crop_w}x{crop_h} Meter, 1:1 Pixel ohne Skalierung."
```

## 3. Dachneigung / Dachschräge → Flächenmultiplikator

Das Vision-Modell sieht das Dach von oben = **projizierte Grundfläche**.
Die tatsächliche Dachfläche ist bei Schrägdächern größer.

### Formel

```
tatsächliche_fläche = projizierte_fläche / cos(neigung)
```

### Multiplikatoren nach Dachtyp

| Dachtyp          | Typische Neigung | Multiplikator | Effekt          |
|------------------|------------------|---------------|-----------------|
| Flachdach        | 0-5°             | 1.00          | —               |
| Pultdach         | 10-15°           | 1.02 – 1.04   | +2-4%           |
| Satteldach       | 25-35°           | 1.10 – 1.22   | +10-22%         |
| Satteldach steil | 40-50°           | 1.31 – 1.56   | +31-56%         |
| Walmdach         | 25-30°           | 1.10 – 1.15   | +10-15%         |
| Mansarddach      | 60-70° (unten)   | komplex       | nur oberer Teil |

### Config (PV_D-A-CH.toml)

```toml
[vision.roof_slope_multiplier]
flat = 1.00
pultdach = 1.03
satteldach = 1.15
satteldach_steil = 1.31
walmdach = 1.12
default = 1.10
```

### Umsetzung

1. Vision-Frage in TOML ergänzen:
   ```toml
   roof_type = { type = "string", question = "Welcher Dachtyp: flat, satteldach, pultdach, walmdach, mansarddach, satteldach_steil?" }
   ```
2. Nach Vision-Call: Multiplikator aus Config nachschlagen
3. Neue berechnete Spalten in DB:
   - `roof_area_corrected_sqm` = `roof_area_total_sqm * multiplikator`
   - `roof_area_usable_corrected_sqm` = `roof_area_usable_sqm * multiplikator`
   - `potential_module_count_corrected` = neu berechnet auf korrigierter Fläche
4. Im Datenblatt (savepic) beide Werte zeigen

## 4. Gebäude-Crop

DOP hat 20cm/Pixel. Bei 120m auf 768px = ~15.6cm/px. Näher ranzoomen am WMS
bringt keine neuen Pixel, interpoliert nur.

**Stattdessen: Crop aus dem bestehenden Bild.**

- Gebäudepolygon → Bounding Box → Ausschneiden mit großzügigem Padding
- **NICHT skalieren** — Crop 1:1 mittig auf weiße 768×768 Leinwand setzen
- Als zusätzliches Bild, Overlay + Clean bleiben unverändert
- Sinnvoll bei kleinen Gebäuden, NICHT bei großen die schon das Bild füllen
- Braucht `overlay = true` (ohne Polygon kein Crop möglich)

### Config

```toml
[imagery]
overlay = true       # Gebäudepolygon + Hausnummer
crop = true          # 1:1 Crop auf weißer Leinwand (braucht overlay)
calibration = true   # Sportplatz + Examples mitschicken (braucht overlay)
```

Logik:

```
REQUIRED: ( PLAIN | OVERLAY ) | PERMITTED: ( CALIBRATION )
```

- REQUIRED: Mindestens eins muss true sein → sonst Fehler + Exit
- PERMITTED: Darf dazu, muss aber nicht
- `crop` braucht Gebäudepolygon (Way/WKT in DB) — kein Polygon → kein Crop, wird übersprungen
- Bilder in `maps/`, Einträge in `map_sources.toml` pro Kartenquelle

## 5. Referenz-Examples für PV-Erkennung

4 Referenzbilder pro Kartenquelle, aus der gleichen PLZ-Region:

| # | Typ | PV | Zweck |
|---|---|---|---|
| 1 | Fußballfeld | — | Maßstab-Kalibrierung (auto via calibration.py) |
| 2 | Dach mit PV | true | Positiv-Beispiel |
| 3 | Dach mit PV (anderer Typ) | true | Positiv-Beispiel |
| 4 | Dunkles/gemischtes Dach | **false** | Negativ-Beispiel |

- Nr. 1 automatisch, Nr. 2-4 vom User in `examples/cases.toml` gepflegt
- Bilder als unbearbeiteter Blob von der gleichen Kartenquelle
- Bei Skip eines Examples: Grid passt sich an (3 statt 4)

## 6. Bildaufbau: Dynamisches Grid

Grid wächst je nachdem wie viele Referenzbilder vorhanden sind.
Mindestens: Overlay + Clean (wie bisher). Alles weitere optional.

### Feste Bilder (immer)

- **Overlay** (rot + Hausnummer, 120m) — wie bisher
- **Clean** (ohne Markup, 120m) — wie bisher

### Optionale Bilder (wachsen on-the-fly)

- **Crop** — wenn Gebäudepolygon vorhanden
- **Sportplatz** — wenn calibration.py was findet
- **PV-Examples** — aus `--interactive` getakt, beliebig viele

### Layout-Logik

- 2 Paare pro Zeile (Bild + Erklärungsspalte)
- Zeilen wachsen dynamisch: 2 Bilder → 1 Zeile, 6 Bilder → 3 Zeilen
- Erklärungsspalten schmaler (~70/30)
- Oben links = Overlay (Hauptbild) → immer erste Position

### Referenz-Verwaltung

- Getakte Examples werden in `maps/` gespeichert
- Einträge kommen in `map_sources.toml` zur jeweiligen Kartenquelle
- Dort können sie bei Bedarf auskommentiert werden
- Nur nicht-auskommentierte Einträge werden beim Vision-Call mitgeschickt
- Datenblatt (savepic) bleibt ein separates JPG wie bisher

## 7. Interaktiver Modus (`--interactive`)

Flag: `--interactive` — läuft wie normaler Run, aber mit User-in-the-Loop.

### Ablauf

```
$ python3 PV_D-A-CH.py --plz 83367 --country DE --interactive

0. Sportplatz aus der Nähe wird automatisch geholt (calibration.py)
   → Gespeichert in maps/
   → Wird ab sofort bei jedem Call als Kalibrierung mitgeschickt

[1/245] Salzburger Straße 1
  → Vision-Call (mit Kalibrierbild falls vorhanden)
  → Ergebnis im Terminal
  → xdg-open öffnet das Bild

  [ENTER] next | [t] take: _

  User drückt ENTER → normaler Durchlauf (DB + savepic wie immer)

[2/245] Salzburger Straße 2
  → Vision-Call → Bild öffnet sich

  > t PV Satteldach aufliegend, Module gut sichtbar

  User tippt "t" + Kommentar:
  → Bild wird in maps/ gespeichert (Blob, unbearbeitet)
  → Eintrag in cases.toml (Adresse, Koordinaten, Kommentar, PV=true/false)
  → KEIN DB-Eintrag für diese Adresse
  → Kein savepic
  → Ab dem nächsten Call wird dieses Bild als Referenz mitgeschickt

[3/245] Salzburger Straße 3
  → Vision-Call MIT Kalibrierbild + dem eben getakten Referenzbild
  ...
```

### Take-Syntax

- `t <kommentar>` → PV=true Example (PV auf dem Dach erkannt)
- `tn <kommentar>` → PV=false Example (kein PV, Negativ-Beispiel)
- `ENTER` → next, normaler Durchlauf

### Was passiert bei "take"

1. Blob wird 1:1 gespeichert (kein Resize, kein Edit) → `maps/`
2. Eintrag in `cases.toml`: Adresse, Koordinaten, Kommentar, PV-Status, Kartenquelle
3. Adresse wird NICHT in MariaDB geschrieben (kein normaler Datensatz)
4. Ab sofort wird das Bild beim Vision-Call als Referenz mitgeschickt
5. Examples bauen sich on-the-fly auf während man durchscrollt

### Sportplatz-Kalibrierung (Schritt 0, vor dem Loop)

Vor dem eigentlichen Loop wird der Sportplatz geholt/abgefragt:

```
$ python3 PV_D-A-CH.py --plz 83367 --country DE --interactive

Kartenquelle: LDBV Bayern DOP 20cm
Suche Sportplatz nahe PLZ 83367 ...

Fall A — Sportplatz via Overpass gefunden:
  Sportplatz gefunden: 47.9407, 12.6985
  → xdg-open zeigt Bild
  [ENTER] ok | [s] skip | [k] eigene Koordinaten: _

  > ENTER
  Text: "Standardfußballfeld 105 x 68m (DIN 68035/FIFA)"
  Anpassen? [ENTER] übernehmen | Text eingeben: _
  > Vereinsheim mit PV-Modulen ebenfalls sichtbar
  → Gespeichert: examples/ldbv_bayern/47.9407_12.6985.jpg

Fall B — Kein Sportplatz gefunden:
  ✗ Kein Sportplatz in 15km Umkreis.
  [s] skip | Koordinaten eingeben (z.B. 47.9407,12.6985): _
  > 47.9407418,12.6984699
  → xdg-open zeigt Bild
  [ENTER] ok | [s] skip | [k] andere Koordinaten: _
  ...

Fall C — User will skippen:
  > s
  → Kein Kalibrierbild, weiter mit normalem Loop
```

### Speicherung

Bild + Metadaten landen in TOML (Dateiname = Koordinaten):

```toml
[calibration."47.9407_12.6985"]
image = "47.9407_12.6985.jpg"
lat = 47.9407418
lon = 12.6984699
text = "Standardfußballfeld 105 x 68m (DIN 68035/FIFA). Vereinsheim mit PV-Modulen ebenfalls sichtbar"
plz = "83367"
source = "LDBV Bayern DOP 20cm"
date = "2026-03-15"
```

- Blob als JPG in `maps/`
- Dateiname = Koordinaten: `47.9407_12.6985.jpg`
- Text = Standardvorlage + optionale User-Ergänzung
- Kann in der TOML auskommentiert werden → wird dann nicht mitgeschickt
- Alles optional — skip am Anfang = kein Kalibrierbild, kein Fehler

### Warum Sportplatz > Schwimmbad

- Feldgröße ist DIN-fix (105×68m), unabhängig von Liga/Verein
- Schwimmbäder variieren (25m/50m, 4-10 Bahnen, Freibad vs. Hallenbad)
- Fußballplatz gibt's in jedem Dorf
- Linien + Mittelkreis im Sat-Bild eindeutig erkennbar

### Abhängigkeiten

- Braucht X11 / Display für `xdg-open` (läuft auf Forky mit KDE)
- calibration.py muss fertig sein
- 4×4 Grid-Logik (Punkt 6) für die Bildkomposition

## 8. Auflösungs-Optimierung (M4, später)

Wenn die Ergebnisse mit dem 4×4 Grid stimmen, testen:
- Gesamtgröße reduzieren und prüfen ab wann Qualität kippt
- Ziel: kleinstmögliches Bild bei gleichbleibender Accuracy
- Spart Tokens und Kosten bei Massenverarbeitung
