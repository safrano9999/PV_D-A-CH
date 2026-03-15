# Spickzettel: Anstehende Integration ins Hauptskript

## 1. Kalibrierbild (calibration.py → PV_D-A-CH.py)

- `from calibration import get_calibration`
- Einmal pro Crawl-PLZ aufrufen (nicht pro Adresse!)
- Ergebnis als drittes Bild **links** neben Overlay + Clean
- `prompt_hint` in den Vision-Prompt einbauen
- NUR mitschicken wenn Kalibrierung erfolgreich (kein Pflichtfeld)

## 2. Dachneigung / Dachschräge → Flächenmultiplikator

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

### Default-Werte für Config (PV_D-A-CH.toml)

```toml
[vision.roof_slope_multiplier]
flat = 1.00           # Flachdach, 0-5°
pultdach = 1.03       # Pultdach, ~12°
satteldach = 1.15     # Satteldach, ~30° (häufigster Fall DE)
satteldach_steil = 1.31  # Steileres Satteldach, ~40°
walmdach = 1.12       # Walmdach, ~27°
default = 1.10        # Fallback wenn Dachtyp unklar
```

### Umsetzung

1. Vision-Frage ergänzen: **Dachtyp erkennen** (flat/satteldach/walmdach/pultdach)
   - Neue Frage in `[vision.questions]`:
     ```toml
     roof_type = { type = "string", question = "Welcher Dachtyp: flat, satteldach, pultdach, walmdach, mansarddach, satteldach_steil?" }
     ```
2. Nach Vision-Call: Multiplikator aus Config nachschlagen
3. Neue berechnete Spalten:
   - `roof_area_corrected_sqm` = `roof_area_total_sqm * multiplikator`
   - `roof_area_usable_corrected_sqm` = `roof_area_usable_sqm * multiplikator`
   - `potential_module_count_corrected` = neu berechnet auf korrigierter Fläche
4. In DB + Datenblatt (savepic) beide Werte zeigen:
   - "Dachfläche (Draufsicht): 120 m²"
   - "Dachfläche (korrigiert, ~30° Satteldach): 138 m²"

### Warum wichtig

- Bei Satteldach 30°: **+15% Fläche** = mehrere Module mehr
- Bei steilem Dach: bis zu **+50%** — massiver Unterschied
- Flachdach: kein Effekt, bleibt bei ×1.0
- Die Korrektur ist ein simpler Multiplikator, kein neuer Vision-Call nötig

## 3. Gebäude-Crop für PV-Erkennung (Idee)

Das DOP hat 20cm/Pixel. Bei 120m auf 768px nutzen wir ~15.6cm/px — fast die volle
Auflösung der Quelle. Näher ranzoomen bringt keine neuen Pixel, der WMS interpoliert nur.

**Stattdessen: Crop aus dem bestehenden Bild.**

### Prinzip

1. Gebäudepolygon → Bounding Box in Pixeln berechnen (haben wir schon via `wkt_to_pixel_coords`)
2. Rechteck um das Polygon mit etwas Padding (z.B. +20%) ausschneiden
3. **NICHT skalieren/strecken** — den Crop 1:1 als Blob beibehalten
4. Als zusätzliches Bild im Vision-Call mitschicken

### Wichtig: Kein Resize!

- Crop bleibt in Originalpixeln, keine Interpolation, kein Upscale
- Crop mittig auf **weiße 768×768 Leinwand** setzen (PIL: `Image.new("RGB", (768,768), (255,255,255))` → `.paste(crop, offset)`)
- Großzügiges Padding drumherum (Crop nicht randlos, genug Weißraum)
- Weißer Rand = klares Signal an das Modell: "das ist ein Detail-Crop, kein vollständiges Bild"
- Maßstab im Prompt anpassen: "Dieser Crop zeigt {crop_w/px_per_m:.0f}x{crop_h/px_per_m:.0f} Meter, 1:1 Pixel ohne Skalierung"

### Wann sinnvoll

- Bei kleinen Gebäuden (EFH, Garage) die im 120m-Bild untergehen
- Für PV-Erkennung: Module bei 11×7px kaum unterscheidbar, im Crop deutlicher
- NICHT für Gewerbe/große Objekte die ohnehin das Bild füllen

### Risiko

- Zu kleiner Crop → Modell verliert Kontext (Nachbargebäude, Orientierung)
- Deshalb: Crop **zusätzlich** zum 120m-Bild, nicht stattdessen

### Bildaufbau: 4×4 Grid (Bild + Erklärung)

Jedes Bild bekommt eine schmale Erklärungsspalte rechts daneben.
2 Paare pro Zeile, 4 Zeilen. Erklärungsspalten schmaler (~70/30 Ratio).

```
┌──────────┬───────┬──────────┬───────┐
│ Overlay  │← Ziel │ Clean    │← Sat  │
│ rot+Nr   │ gebäu-│ pur      │ ohne  │
│ 120m     │ de    │ 120m     │ Markup│
├──────────┼───────┼──────────┼───────┤
│ Crop     │← De-  │ Daten-   │← Er-  │
│ 1:1 weiß │ tail  │ blatt    │ geb.  │
│ Padding  │ Dach  │          │       │
├──────────┼───────┼──────────┼───────┤
│ Fußball  │← Maß- │ PV ✓     │← PV   │
│ feld     │ stab  │ Typ 1    │ aufl. │
│ (auto)   │105x68 │ (user)   │       │
├──────────┼───────┼──────────┼───────┤
│ PV ✓     │← PV   │ Dunkel   │← PV   │
│ Typ 2    │ Flach │ Dach     │  ✗    │
│ (user)   │ dach  │ (user)   │ kein! │
└──────────┴───────┴──────────┴───────┘
 Zeile 1-2: ANALYSE  (Overlay, Clean, Crop, Savepic)
 Zeile 3-4: REFERENZ (Kalibrierung + PV-Examples)
```

- Oben links = Hauptbild (Overlay mit Markierung) → Blick geht sofort dahin
- Crop, Clean, Datenblatt ergänzen die Analyse
- Unten: Referenzbilder als Kontext (Maßstab + PV-Examples)
- Overlay + Clean bleiben UNVERÄNDERT (wie bisher)

## 4. Referenz-Examples für PV-Erkennung

6 Referenzbilder pro Kartenquelle, aus der gleichen PLZ-Region:

| # | Typ | Zweck |
|---|---|---|
| 1 | Fußballfeld | Maßstab-Kalibrierung (automatisch via calibration.py) |
| 2 | Industrie-Flachdach + PV | PV positiv, Aufständerung |
| 3 | MFH Satteldach + PV | PV positiv, aufliegend |
| 4 | Indach-PV | PV positiv, schwer erkennbar |
| 5 | Solarthermie | PV **negativ** — kein PV! |
| 6 | Dunkles Dach ohne PV | PV **negativ** — Verwechslungsgefahr |

- Nr. 1 kommt automatisch aus calibration.py
- Nr. 2-6 werden manuell in `examples/cases.toml` gepflegt (Adressen pro PLZ)
- Bilder werden aus der gleichen Kartenquelle gezogen wie der Crawl
- Alle Bilder als unbearbeiteter Blob, kein Photoshop/GIMP
