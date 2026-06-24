"""Interactive mode: Calibration, take/skip dialog."""

from pathlib import Path

import requests
from PIL import Image

import shared
from imagery import fetch_image_wms_clean, fetch_image_direct_clean

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib


CALIBRATION_FILE = "calibration.toml"


def _load_calibration():
    """Lädt calibration.toml, gibt dict zurück oder leeres dict."""
    if not Path(CALIBRATION_FILE).exists():
        return {}
    with open(CALIBRATION_FILE, "rb") as f:
        return tomllib.load(f)


def _save_calibration(data):
    """Speichert calibration.toml."""
    lines = ["# calibration.toml – Kalibrierpunkte für PV D-A-CH\n"]
    for key, entry in data.items():
        lines.append(f'["{key}"]')
        for k, v in entry.items():
            if isinstance(v, str):
                lines.append(f'{k} = "{v}"')
            elif isinstance(v, float):
                lines.append(f"{k} = {v}")
            elif isinstance(v, int):
                lines.append(f"{k} = {v}")
        lines.append("")
    with open(CALIBRATION_FILE, "w") as f:
        f.write("\n".join(lines))


def _fetch_calibration_at(lat, lon, source_cfg, imagery_cfg):
    """Holt Sat-Bild an gegebenen Koordinaten (für Kalibrierung)."""
    if source_cfg["type"] == "wms":
        return fetch_image_wms_clean(lat, lon, source_cfg, imagery_cfg)
    else:
        return fetch_image_direct_clean(lat, lon, source_cfg, imagery_cfg)


def _plz_to_center(engine, plz, country):
    """Holt Mittelpunkt einer PLZ aus DB (avg lat/lon)."""
    from sqlalchemy import text
    with engine.connect() as conn:
        row = conn.execute(text(
            f"SELECT AVG(lat), AVG(lon) FROM {shared.table_name()} WHERE plz = :plz AND country = :country"
        ), {"plz": plz, "country": country}).fetchone()
    if row and row[0] is not None:
        return float(row[0]), float(row[1])
    return None, None


def _calibration_filename(plz, source_name, edge):
    """Erzeugt eindeutigen Dateinamen für Kalibrierbild."""
    safe_name = source_name.replace(" ", "_").replace("/", "_").lower()
    return f"{plz}_{safe_name}_edge{edge}.jpg"


def load_calibration_image(lat, lon, plz, source_cfg, imagery_cfg):
    """Lädt Kalibrierbild von Datei. Prüft edge- und Karten-Match.
    Returns (image, info_dict) oder (None, None)."""
    cal = _load_calibration()
    entry = cal.get(plz)
    if not entry:
        return None, None

    current_edge = imagery_cfg.get("edge", 120)
    current_source = source_cfg.get("name", "unknown")
    stored_edge = entry.get("edge")
    stored_source = entry.get("source_name", "")

    # Edge-Check
    if stored_edge is not None and stored_edge != current_edge:
        print(f"  Kalibrierpunkt für PLZ {plz} hat edge={stored_edge}, aktuell edge={current_edge} — neu kalibrieren nötig.")
        return None, None

    # Karten-Check
    if stored_source and stored_source != current_source:
        print(f"  Kalibrierpunkt für PLZ {plz} nutzt Karte '{stored_source}', aktuell '{current_source}' — neu kalibrieren nötig.")
        return None, None

    # Bild von Datei laden
    image_path = entry.get("image_path", "")
    if image_path and Path(image_path).exists():
        image = Image.open(image_path)
        if shared.VERBOSE:
            print(f"  [VERBOSE] Kalibrierbild geladen: {image_path}")
    else:
        # Fallback: neu fetchen
        cal_lat = entry["lat"]
        cal_lon = entry["lon"]
        image = _fetch_calibration_at(cal_lat, cal_lon, source_cfg, imagery_cfg)
        if shared.VERBOSE:
            print(f"  [VERBOSE] Kalibrierbild neu geladen (Datei nicht gefunden: {image_path})")

    info = {
        "ref_label": entry.get("label", "Referenzobjekt"),
        "ref_dimensions": entry.get("dimensions", ""),
        "ref_area_sqm": entry.get("area_sqm", ""),
        "ref_din": entry.get("din", ""),
        "prompt_text": entry.get("prompt_text", ""),
    }
    return image, info


def _overpass_sportplatz(lat, lon, radius=2000):
    """Sucht Sportplätze via Overpass im Umkreis. Gibt Liste von (name, lat, lon) zurück."""
    query = f"""[out:json][timeout:10];
(
  way["leisure"="pitch"]["sport"="soccer"](around:{radius},{lat},{lon});
);
out center;"""
    try:
        resp = requests.post(shared.OVERPASS_URL, data={"data": query}, timeout=15)
        resp.raise_for_status()
        results = []
        for el in resp.json().get("elements", []):
            name = el.get("tags", {}).get("name", "Sportplatz")
            c = el.get("center", {})
            if c:
                results.append((name, c["lat"], c["lon"]))
        return results
    except Exception:
        return []


def interactive_calibration(engine, plz, country, source_cfg, imagery_cfg):
    """Interaktive Kalibrierung: User wählt Referenzpunkt.
    Overpass-Suche ist nur ein Tipp — User gibt immer selbst Koordinaten ein."""
    current_edge = imagery_cfg.get("edge", 120)
    source_name = source_cfg.get("name", "unknown")

    # Vorhandenen Kalibrierpunkt prüfen
    cal = _load_calibration()
    if plz in cal:
        entry = cal[plz]
        stored_edge = entry.get("edge")
        stored_source = entry.get("source_name", "")
        if stored_edge == current_edge and stored_source == source_name:
            print(f"  Kalibrierpunkt für PLZ {plz} vorhanden (edge={stored_edge}m, Karte={stored_source}).")
            return
        else:
            reasons = []
            if stored_edge != current_edge:
                reasons.append(f"edge={stored_edge}→{current_edge}")
            if stored_source != source_name:
                reasons.append(f"Karte={stored_source}→{source_name}")
            print(f"  Kalibrierpunkt für PLZ {plz} veraltet ({', '.join(reasons)}) — neu kalibrieren.")

    print(f"\n  Kalibrierpunkt wählen (innerhalb von {current_edge}x{current_edge}m, z.B. Fussballplatz)")
    print(f"  Karte: {source_name}")

    # PLZ-Center für Overpass-Suche
    center_lat, center_lon = _plz_to_center(engine, plz, country)
    if center_lat:
        pitches = _overpass_sportplatz(center_lat, center_lon)
        if pitches:
            print(f"  Tipp: Sportplatz in der Nähe: {pitches[0][0]} ({pitches[0][1]:.5f}, {pitches[0][2]:.5f})")

    while True:
        try:
            raw = input("  Koordinaten eingeben (z.B. 47.9407,12.6985) oder [s] skip: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n  Kalibrierung abgebrochen.")
            return

        if raw.lower() == "s":
            print("  Kalibrierung übersprungen.")
            return

        try:
            parts = raw.replace(";", ",").split(",")
            cal_lat = shared._parse_coordinates(parts[0])
            cal_lon = shared._parse_coordinates(parts[1])
        except (ValueError, IndexError):
            print("  Ungültige Eingabe. Format: 47.9407,12.6985")
            continue

        # Bild holen und anzeigen
        print(f"  Lade Bild bei {cal_lat:.5f}, {cal_lon:.5f} …")
        try:
            image = _fetch_calibration_at(cal_lat, cal_lon, source_cfg, imagery_cfg)
            image.show()
        except Exception as e:
            print(f"  Fehler beim Laden: {e}")
            continue

        choice = input("  [ok] übernehmen | [k] Koordinaten korrigieren | [s] skip: ").strip().lower()
        if choice == "ok":
            label = input("  Label (z.B. Fussballplatz Waging): ").strip() or "Referenzobjekt"
            dimensions = input("  Dimensionen (z.B. 100x65m): ").strip()
            area_str = input("  Fläche in m² (z.B. 6500): ").strip()
            din = input("  DIN/Norm (z.B. FIFA Regelspielfeld): ").strip()
            print("  Prompt-Text für dieses Kalibrierbild (wird an die Vision geschickt):")
            prompt_text = input("  > ").strip()

            area_sqm = float(area_str) if area_str else 0.0

            # Bild speichern
            cal_dir = Path("calibration")
            cal_dir.mkdir(exist_ok=True)
            filename = _calibration_filename(plz, source_name, current_edge)
            image_path = str(cal_dir / filename)
            image.save(image_path, "JPEG", quality=95)
            print(f"  Kalibrierbild gespeichert: {image_path}")

            cal[plz] = {
                "lat": cal_lat,
                "lon": cal_lon,
                "edge": current_edge,
                "source_name": source_name,
                "image_path": image_path,
                "label": label,
                "dimensions": dimensions,
                "area_sqm": area_sqm,
                "din": din,
                "prompt_text": prompt_text,
            }
            _save_calibration(cal)
            print(f"  Kalibrierpunkt gespeichert: {label} (edge={current_edge}m, Karte={source_name})")
            return
        elif choice == "s":
            print("  Kalibrierung übersprungen.")
            return
        # choice == "k" oder alles andere → nächste Runde


REFERENCES_FILE = "references.toml"


def _load_references():
    """Lädt references.toml, gibt dict zurück oder leeres dict."""
    if not Path(REFERENCES_FILE).exists():
        return {}
    with open(REFERENCES_FILE, "rb") as f:
        return tomllib.load(f)


def _save_references(data):
    """Speichert references.toml."""
    lines = ["# references.toml – Referenzbilder für PV D-A-CH Vision\n"]
    for key, entry in data.items():
        lines.append(f'["{key}"]')
        for k, v in entry.items():
            if isinstance(v, str):
                lines.append(f'{k} = "{v}"')
            elif isinstance(v, float):
                lines.append(f"{k} = {v}")
            elif isinstance(v, int):
                lines.append(f"{k} = {v}")
        lines.append("")
    with open(REFERENCES_FILE, "w") as f:
        f.write("\n".join(lines))


def load_reference_images():
    """Lädt alle Referenzbilder. Returns Liste von (PIL.Image, prompt_text) Tupeln."""
    refs = _load_references()
    result = []
    for key, entry in refs.items():
        image_path = entry.get("image_path", "")
        prompt_text = entry.get("prompt_text", "")
        if image_path and Path(image_path).exists():
            img = Image.open(image_path)
            result.append((img, prompt_text))
            if shared.VERBOSE:
                print(f"  [VERBOSE] Referenzbild geladen: {image_path}")
        elif shared.VERBOSE:
            print(f"  [VERBOSE] Referenzbild nicht gefunden: {image_path}")
    return result


def interactive_review(image, datasheet_path, plz="", street="", housenumber=""):
    """Zeigt Datenblatt und fragt continue/reference.
    Returns 'continue' (in DB, weiter) oder 'reference' (nicht in DB, als Referenz sichern)."""
    try:
        ds = Image.open(datasheet_path)
        ds.show()
    except Exception:
        image.show()

    while True:
        choice = input("  [ENTER] continue | [r] use as reference: ").strip().lower()
        if choice == "":
            return "continue"
        elif choice == "r":
            # Prompt-Text abfragen
            print("  Erklärung für dieses Referenzbild (wird als Text ans LLM geschickt):")
            prompt_text = input("  > ").strip()

            # Bild speichern
            ref_dir = Path("references")
            ref_dir.mkdir(exist_ok=True)
            safe_street = street.replace(" ", "_").replace("/", "_")
            safe_hn = housenumber.replace("/", "_")
            filename = f"ref_{plz}_{safe_street}_{safe_hn}.jpg"
            image_path = str(ref_dir / filename)
            image.save(image_path, "JPEG", quality=95)
            print(f"  Referenzbild gespeichert: {image_path}")

            # In TOML speichern
            refs = _load_references()
            ref_key = f"{plz}_{safe_street}_{safe_hn}"
            refs[ref_key] = {
                "plz": plz,
                "street": street,
                "housenumber": housenumber,
                "image_path": image_path,
                "prompt_text": prompt_text,
            }
            _save_references(refs)
            print(f"  Referenz gespeichert: {ref_key}")
            return "reference"
