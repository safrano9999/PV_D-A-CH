#!/usr/bin/env python3
"""
PV D-A-CH: Automatische Maßstab-Kalibrierung per Referenzobjekt.

Sucht das nächstgelegene genormte Objekt (Fußballplatz, Schwimmbad) via Overpass,
zieht ein Sat-Bild davon und generiert ein annotiertes Kalibrierbild.

Standalone:
    python3 calibration.py --plz 83367 --country DE [--verbose]
    python3 calibration.py --lat 47.86 --lon 12.88 [--verbose]

Als Modul:
    from calibration import get_calibration
    cal = get_calibration(lat, lon, plz, source_cfg, imagery_cfg)
"""

import argparse
import json
import math
import os
import sys
import time
from datetime import datetime
from io import BytesIO
from pathlib import Path

import requests
from PIL import Image, ImageDraw, ImageFont

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

OVERPASS_URL = os.environ.get("PV_DACH_OVERPASS_URL", "https://overpass-api.de/api/interpreter")
SCRIPT_DIR = Path(__file__).parent
CACHE_DIR = SCRIPT_DIR / "examples" / "_calibration_cache"
OUTPUT_DIR = SCRIPT_DIR / "examples"
MAP_SOURCES_FILE = SCRIPT_DIR / "map_sources.toml"

# ─── Genormte Referenzobjekte ────────────────────────────────────────

REFERENCE_OBJECTS = [
    {
        "query_tags": '["leisure"="pitch"]["sport"="soccer"]',
        "type": "soccer_pitch",
        "label": "Fußballfeld",
        "dimensions": "105 x 68m",
        "length_m": 105,
        "width_m": 68,
        "area_sqm": 7140,
        "din": "DIN 68035 / FIFA",
    },
    {
        "query_tags": '["leisure"="swimming_pool"]',
        "type": "swimming_pool_50m",
        "label": "50m-Schwimmbecken",
        "dimensions": "50 x 25m",
        "length_m": 50,
        "width_m": 25,
        "area_sqm": 1250,
        "din": "DIN EN 13451",
    },
    {
        "query_tags": '["leisure"="pitch"]["sport"="tennis"]',
        "type": "tennis_court",
        "label": "Tennisplatz",
        "dimensions": "23.77 x 10.97m",
        "length_m": 23.77,
        "width_m": 10.97,
        "area_sqm": 261,
        "din": "ITF",
    },
]

PLZ_LENGTH = {"DE": 5, "AT": 4, "CH": 4}


# ─── Kartenquelle ermitteln ──────────────────────────────────────────

def _load_map_sources():
    """Lädt map_sources.toml."""
    if not MAP_SOURCES_FILE.exists():
        return {}
    with open(MAP_SOURCES_FILE, "rb") as f:
        return tomllib.load(f)


def _find_source_for_plz(plz, country="DE"):
    """Findet die passende Kartenquelle für eine PLZ (wie im Hauptskript)."""
    sources = _load_map_sources()
    plz_sources = sources.get("plz", {})

    # Exakter Match
    if plz in plz_sources:
        return plz_sources[plz]

    # Wildcard-Match (z.B. "83*")
    for key, cfg in plz_sources.items():
        if key.endswith("*") and plz.startswith(key[:-1]):
            return cfg

    # Default
    return sources.get("default", {})


# ─── Overpass: Referenzobjekt finden ─────────────────────────────────

def _plz_to_center(plz, country="DE"):
    """Holt den Mittelpunkt einer PLZ via Overpass/Nominatim."""
    try:
        resp = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={"postalcode": plz, "country": country, "format": "json", "limit": 1},
            headers={"User-Agent": "PV-DACH-Calibration/1.0"},
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
        if data:
            return float(data[0]["lat"]), float(data[0]["lon"])
    except Exception as e:
        print(f"  ⚠ Nominatim-Fehler: {e}")
    return None, None


def _overpass_find_nearest(lat, lon, radius_km=15, verbose=False):
    """Sucht das nächste genormte Referenzobjekt via Overpass API."""
    r = radius_km * 1000

    for ref in REFERENCE_OBJECTS:
        query = f"""
        [out:json][timeout:25];
        way{ref['query_tags']}(around:{r},{lat},{lon});
        out center meta 1;
        """
        if verbose:
            print(f"  [VERBOSE] Overpass: suche {ref['type']} im Umkreis {radius_km}km ...")
        try:
            resp = requests.post(OVERPASS_URL, data={"data": query}, timeout=30)
            resp.raise_for_status()
            data = resp.json()
            elements = data.get("elements", [])
            if elements:
                el = elements[0]
                center = el.get("center", {})
                return {
                    "osm_id": el["id"],
                    "lat": center["lat"],
                    "lon": center["lon"],
                    "osm_timestamp": el.get("timestamp"),
                    "name": el.get("tags", {}).get("name", ""),
                    "ref": ref,
                }
            if verbose:
                print(f"  [VERBOSE]   → kein {ref['type']} gefunden")
        except Exception as e:
            print(f"  ⚠ Overpass-Fehler bei {ref['type']}: {e}")
        time.sleep(1)

    return None


# ─── Sat-Bild holen ─────────────────────────────────────────────────

def _fetch_wms_image(lat, lon, source_cfg, size=768, radius_m=80):
    """Holt ein WMS-Sat-Bild."""
    from owslib.wms import WebMapService

    radius_deg = radius_m / 111320.0
    bbox = (lon - radius_deg, lat - radius_deg, lon + radius_deg, lat + radius_deg)

    wms = WebMapService(source_cfg["url"], version="1.1.1")
    resp = wms.getmap(
        layers=[source_cfg["layer"]],
        srs="EPSG:4326",
        bbox=bbox,
        size=(size, size),
        format="image/jpeg",
        timeout=30,
    )
    return Image.open(BytesIO(resp.read()))


def _fetch_xyz_image(lat, lon, source_cfg, size=768, zoom=19):
    """Holt ein XYZ-Tile-Sat-Bild."""
    n = 2 ** zoom
    xtile = int((lon + 180) / 360 * n)
    ytile = int((1 - math.log(math.tan(math.radians(lat)) + 1 / math.cos(math.radians(lat))) / math.pi) / 2 * n)

    url = source_cfg["url"].format(z=zoom, x=xtile, y=ytile)
    resp = requests.get(url, timeout=30)
    resp.raise_for_status()
    return Image.open(BytesIO(resp.content))


def _fetch_image(lat, lon, source_cfg, imagery_cfg=None):
    """Holt Sat-Bild (WMS oder XYZ)."""
    source_type = source_cfg.get("type", "wms")
    if source_type == "wms":
        return _fetch_wms_image(lat, lon, source_cfg)
    elif source_type in ("xyz", "tms"):
        zoom = imagery_cfg.get("zoom", 19) if imagery_cfg else 19
        return _fetch_xyz_image(lat, lon, source_cfg, zoom=zoom)
    return None


# ─── Bild annotieren ────────────────────────────────────────────────

def _load_font(size, bold=False):
    """Lädt DejaVu-Font oder Default."""
    try:
        variant = "Bold" if bold else ""
        return ImageFont.truetype(f"/usr/share/fonts/truetype/dejavu/DejaVuSans{'-' + variant if variant else ''}.ttf", size)
    except (IOError, OSError):
        return ImageFont.load_default()


def _draw_text_with_bg(draw, x, y, text, font, fill=(255, 255, 0), bg=(0, 0, 0, 180)):
    """Text mit halbtransparentem Hintergrund."""
    bbox = draw.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    draw.rectangle([x - 4, y - 2, x + tw + 4, y + th + 2], fill=bg)
    draw.text((x, y), text, fill=fill, font=font)
    return th + 6


def _annotate_calibration(img, ref_info, bbox_m=160):
    """Zeichnet Maßstab-Infos und Maßlinien ins Bild."""
    img = img.convert("RGBA")
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    ref = ref_info["ref"]
    w, h = img.size
    px_per_m = w / bbox_m

    # ─── Maßlinien für das Referenzobjekt ───
    # Horizontale Linie (Länge)
    length_px = ref["length_m"] * px_per_m
    width_px = ref["width_m"] * px_per_m
    cx, cy = w // 2, h // 2

    # Länge (horizontal, gelb)
    x1 = cx - length_px / 2
    x2 = cx + length_px / 2
    y_line = h - 60
    draw.line([(x1, y_line), (x2, y_line)], fill=(255, 255, 0, 230), width=3)
    draw.line([(x1, y_line - 8), (x1, y_line + 8)], fill=(255, 255, 0, 230), width=3)
    draw.line([(x2, y_line - 8), (x2, y_line + 8)], fill=(255, 255, 0, 230), width=3)

    font_m = _load_font(14, bold=True)
    label = f"{ref['length_m']}m"
    lbox = draw.textbbox((0, 0), label, font=font_m)
    lw = lbox[2] - lbox[0]
    _draw_text_with_bg(draw, cx - lw // 2, y_line - 22, label, font_m)

    # Breite (vertikal, cyan)
    y1 = cy - width_px / 2
    y2 = cy + width_px / 2
    x_line = w - 50
    draw.line([(x_line, y1), (x_line, y2)], fill=(0, 255, 255, 230), width=3)
    draw.line([(x_line - 8, y1), (x_line + 8, y1)], fill=(0, 255, 255, 230), width=3)
    draw.line([(x_line - 8, y2), (x_line + 8, y2)], fill=(0, 255, 255, 230), width=3)

    label_w = f"{ref['width_m']}m"
    _draw_text_with_bg(draw, x_line - 45, cy - 8, label_w, font_m, fill=(0, 255, 255))

    # ─── Info-Block oben links ───
    font_title = _load_font(16, bold=True)
    font_info = _load_font(13)

    y = 10
    y += _draw_text_with_bg(draw, 10, y, f"KALIBRIERUNG: {ref['label']}", font_title)
    y += _draw_text_with_bg(draw, 10, y, f"Norm: {ref['din']}", font_info, fill=(255, 255, 255))
    y += _draw_text_with_bg(draw, 10, y, f"Fläche: {ref['dimensions']} = {ref['area_sqm']} m²", font_info, fill=(255, 255, 255))
    y += _draw_text_with_bg(draw, 10, y, f"Bildausschnitt: {bbox_m}x{bbox_m}m | 1px = {1/px_per_m:.2f}m", font_info, fill=(255, 255, 255))
    if ref_info.get("name"):
        y += _draw_text_with_bg(draw, 10, y, f"Ort: {ref_info['name']}", font_info, fill=(200, 200, 200))

    # ─── 10m Maßstabsbalken unten rechts ───
    bar_m = 10
    bar_px = bar_m * px_per_m
    bx2 = w - 20
    bx1 = bx2 - bar_px
    by = h - 20
    draw.rectangle([bx1, by - 4, bx2, by + 4], fill=(255, 255, 255, 200))
    draw.rectangle([bx1, by - 4, bx2, by + 4], outline=(0, 0, 0, 200))
    _draw_text_with_bg(draw, bx1, by - 22, f"{bar_m}m", font_m, fill=(255, 255, 255))

    result = Image.alpha_composite(img, overlay)
    return result.convert("RGB")


# ─── Cache ───────────────────────────────────────────────────────────

def _cache_path(plz, source_name):
    safe = source_name.replace(" ", "_").replace("/", "_")
    return CACHE_DIR / f"{plz}_{safe}.json"


# ─── Hauptfunktion ───────────────────────────────────────────────────

def get_calibration(lat, lon, plz, source_cfg, imagery_cfg=None, verbose=False):
    """
    Liefert ein Kalibrierbild + Metadaten.

    Returns:
        dict mit image (PIL), prompt_hint (str), metadata (dict)
        oder None wenn nichts gefunden.
    """
    source_name = source_cfg.get("name", "unknown")
    cache_file = _cache_path(plz, source_name)

    # Cache prüfen
    if cache_file.exists():
        with open(cache_file) as f:
            cached = json.load(f)
        if verbose:
            print(f"  [VERBOSE] Kalibrierung aus Cache: {cached['ref_type']} bei {cached.get('name') or cached['address']}")
        img_path = CACHE_DIR / cached["image_file"]
        if img_path.exists():
            img = Image.open(img_path)
            return {
                "image": img,
                "prompt_hint": cached["prompt_hint"],
                "metadata": cached,
            }

    if verbose:
        print(f"  [VERBOSE] Suche Kalibrierungsobjekt nahe {lat:.4f},{lon:.4f} ...")

    ref_info = _overpass_find_nearest(lat, lon, verbose=verbose)
    if not ref_info:
        if verbose:
            print("  [VERBOSE] Kein Referenzobjekt in 15km Umkreis gefunden")
        return None

    ref = ref_info["ref"]
    if verbose:
        print(f"  ✓ Gefunden: {ref['label']} ({ref_info.get('name', '?')}) bei {ref_info['lat']:.4f},{ref_info['lon']:.4f}")

    # Sat-Bild ziehen
    try:
        img_raw = _fetch_image(ref_info["lat"], ref_info["lon"], source_cfg, imagery_cfg)
    except Exception as e:
        print(f"  ⚠ Kalibrierbild-Fetch fehlgeschlagen: {e}")
        return None

    if img_raw is None:
        return None

    # Annotieren
    bbox_m = 160  # 80m Radius * 2
    img_annotated = _annotate_calibration(img_raw, ref_info, bbox_m)

    # Prompt-Hint
    prompt_hint = (
        f"KALIBRIERUNG: Das erste Bild zeigt ein {ref['label']} ({ref['dimensions']}, {ref['area_sqm']} m², {ref['din']}). "
        f"Der Bildausschnitt ist {bbox_m}x{bbox_m} Meter bei 768x768 Pixeln (1px = {1/(768/bbox_m):.2f}m). "
        f"Nutze dieses Referenzobjekt um den Maßstab korrekt einzuschätzen. "
        f"Ein typisches Einfamilienhaus-Dach ist ca. 10x12m = 120 m²."
    )

    # Cache speichern
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    img_filename = f"{plz}_{source_name.replace(' ', '_')}.jpg"
    img_annotated.save(CACHE_DIR / img_filename, quality=92)

    metadata = {
        "ref_type": ref["type"],
        "ref_label": ref["label"],
        "ref_dimensions": ref["dimensions"],
        "ref_area_sqm": ref["area_sqm"],
        "ref_din": ref["din"],
        "lat": ref_info["lat"],
        "lon": ref_info["lon"],
        "osm_id": ref_info["osm_id"],
        "osm_timestamp": ref_info.get("osm_timestamp"),
        "name": ref_info.get("name", ""),
        "address": plz,
        "source": source_name,
        "snap_date": datetime.now().strftime("%Y-%m-%d"),
        "image_file": img_filename,
        "prompt_hint": prompt_hint,
        "bbox_m": bbox_m,
    }

    with open(cache_file, "w") as f:
        json.dump(metadata, f, indent=2, ensure_ascii=False)

    return {
        "image": img_annotated,
        "prompt_hint": prompt_hint,
        "metadata": metadata,
    }


# ─── CLI ─────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="PV D-A-CH Kalibrierung: Referenzbild generieren")
    parser.add_argument("--plz", help="PLZ für die Kalibrierung")
    parser.add_argument("--country", default="DE", help="Ländercode (DE/AT/CH)")
    parser.add_argument("--lat", type=float, help="Breitengrad (alternativ zu --plz)")
    parser.add_argument("--lon", type=float, help="Längengrad (alternativ zu --plz)")
    parser.add_argument("--verbose", action="store_true", help="Debug-Ausgabe")
    parser.add_argument("--output", help="Ausgabepfad für das Bild (default: examples/<plz>_calibration.jpg)")
    args = parser.parse_args()

    if not args.plz and (args.lat is None or args.lon is None):
        parser.error("Entweder --plz oder --lat + --lon angeben")

    # Koordinaten ermitteln
    if args.lat is not None and args.lon is not None:
        lat, lon = args.lat, args.lon
        plz = args.plz or "unknown"
    else:
        plz = args.plz
        print(f"PLZ {plz} → Koordinaten via Nominatim ...")
        lat, lon = _plz_to_center(plz, args.country)
        if lat is None:
            print(f"  ✘ PLZ {plz} nicht gefunden")
            sys.exit(1)
        print(f"  → {lat:.4f}, {lon:.4f}")

    # Kartenquelle ermitteln
    source_cfg = _find_source_for_plz(plz, args.country)
    if not source_cfg or not source_cfg.get("url"):
        print(f"  ✘ Keine Kartenquelle für PLZ {plz} konfiguriert")
        sys.exit(1)
    print(f"Kartenquelle: {source_cfg.get('name', source_cfg['url'][:60])}")

    # Kalibrierung holen
    result = get_calibration(lat, lon, plz, source_cfg, verbose=args.verbose)

    if result is None:
        print("  ✘ Kein Referenzobjekt gefunden")
        sys.exit(1)

    meta = result["metadata"]
    print(f"\n{'='*60}")
    print(f"Referenz:    {meta['ref_label']} — {meta.get('name', '?')}")
    print(f"Maße:        {meta['ref_dimensions']} = {meta['ref_area_sqm']} m²")
    print(f"Norm:        {meta['ref_din']}")
    print(f"Koordinaten: {meta['lat']:.6f}, {meta['lon']:.6f}")
    print(f"OSM-ID:      {meta['osm_id']}")
    print(f"Quelle:      {meta['source']}")
    print(f"{'='*60}")

    # Bild speichern
    out_path = args.output or str(OUTPUT_DIR / f"{plz}_calibration.jpg")
    result["image"].save(out_path, quality=92)
    print(f"\nBild gespeichert: {out_path}")
    print(f"Prompt-Hint:\n  {result['prompt_hint']}")


if __name__ == "__main__":
    main()
