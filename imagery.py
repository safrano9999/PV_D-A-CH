"""Image fetching, overlay, crop, datasheet generation."""

import base64
import io
import math
import shutil
import subprocess
import time
from pathlib import Path

import requests
from PIL import Image
from sqlalchemy import text

import shared


def validate_imagery_config(imagery_cfg):
    """Prüft imagery-Config: edge muss vorhanden sein, overlay/double konsistent."""
    edge = imagery_cfg.get("edge")
    if edge is None:
        print("WARNUNG: [imagery].edge fehlt, verwende Default 120m")
    if imagery_cfg.get("double", False) and not imagery_cfg.get("overlay", False):
        print("WARNUNG: double=true ohne overlay=true hat keinen Effekt")


def detect_source():
    """Auto-Detection: qgis verfügbar und funktionsfähig? Sonst direct."""
    if shutil.which("qgis_process"):
        if shared.VERBOSE:
            print("  [VERBOSE] Auto-Detection: qgis_process gefunden → qgis")
        return "qgis"
    for runtime in ["podman", "docker"]:
        try:
            result = subprocess.run(
                [runtime, "ps", "--format", "{{.Names}}"],
                capture_output=True, text=True, timeout=5,
            )
            if "qgis" in result.stdout.lower():
                if shared.VERBOSE:
                    print(f"  [VERBOSE] Auto-Detection: QGIS-Container via {runtime} gefunden")
                # Schneller Funktionstest: kann der Container Python starten?
                test = subprocess.run(
                    [runtime, "exec", "qgis", "python3", "-c", "print('ok')"],
                    capture_output=True, text=True, timeout=10,
                )
                if test.returncode == 0 and "ok" in test.stdout:
                    if shared.VERBOSE:
                        print(f"  [VERBOSE] Auto-Detection: QGIS-Container antwortet → qgis")
                    return "qgis"
                elif shared.VERBOSE:
                    print(f"  [VERBOSE] Auto-Detection: QGIS-Container antwortet nicht → direct")
            elif shared.VERBOSE:
                print(f"  [VERBOSE] Auto-Detection: {runtime} vorhanden, kein QGIS-Container")
        except (FileNotFoundError, subprocess.TimeoutExpired):
            if shared.VERBOSE:
                print(f"  [VERBOSE] Auto-Detection: {runtime} nicht gefunden")
            continue
    if shared.VERBOSE:
        print("  [VERBOSE] Auto-Detection: kein QGIS → direct")
    return "direct"


def latlon_to_tile(lat, lon, zoom):
    """Konvertiert lat/lon zu Tile-Koordinaten."""
    n = 2 ** zoom
    x = int((lon + 180.0) / 360.0 * n)
    y = int((1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n)
    return x, y


def wkt_to_pixel_coords(wkt, lat_center, lon_center, radius_m, img_size):
    """Konvertiert WKT-Polygon-Koordinaten zu Pixel-Koordinaten im Bild."""
    # WKT parsen: "POLYGON((lon1 lat1, lon2 lat2, ...))"
    coords_str = wkt.replace("POLYGON((", "").replace("))", "")
    points = []
    radius_deg = radius_m / 111320.0
    for pair in coords_str.split(","):
        lon_s, lat_s = pair.strip().split()
        px = (float(lon_s) - (lon_center - radius_deg)) / (2 * radius_deg) * img_size
        py = ((lat_center + radius_deg) - float(lat_s)) / (2 * radius_deg) * img_size
        points.append((int(px), int(py)))
    return points


def draw_overlay(image, geometry_wkt, housenumber, lat, lon, radius_m):
    """Zeichnet Gebäudepolygon + Hausnummer auf ein Pillow-Image."""
    from PIL import ImageDraw, ImageFont

    overlay = image.copy()
    draw = ImageDraw.Draw(overlay, "RGBA")
    size = image.size[0]

    if geometry_wkt:
        points = wkt_to_pixel_coords(geometry_wkt, lat, lon, radius_m, size)
        # Füllung 20% opacity rot
        draw.polygon(points, fill=(255, 0, 0, 51), outline=(255, 0, 0, 255))

        # Hausnummer als Label in der Mitte des Polygons
        if housenumber and points:
            cx = sum(p[0] for p in points) // len(points)
            cy = sum(p[1] for p in points) // len(points)
            try:
                font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 14)
            except (OSError, IOError):
                font = ImageFont.load_default()
            # Weißer Text mit schwarzem Outline
            for dx in [-1, 0, 1]:
                for dy in [-1, 0, 1]:
                    draw.text((cx + dx, cy + dy), housenumber, fill=(0, 0, 0, 255), font=font, anchor="mm")
            draw.text((cx, cy), housenumber, fill=(255, 255, 255, 255), font=font, anchor="mm")

    return overlay


def compose_image(clean_image, geometry_wkt, housenumber, lat, lon, imagery_cfg):
    """Erstellt Bild je nach overlay/double Config.
    Double: Clean links (①), Overlay rechts (②).
    Returns (combined_image, next_num) — next_num ist die nächste freie Bildnummer."""
    do_overlay = imagery_cfg.get("overlay", True)
    do_double = imagery_cfg.get("double", True)
    radius_m = imagery_cfg.get("edge", 120) / 2

    if not do_overlay:
        return _stamp_number(clean_image, 1), 2

    overlay_image = draw_overlay(clean_image, geometry_wkt, housenumber, lat, lon, radius_m)

    if not do_double:
        return _stamp_number(overlay_image, 2), 3

    # Clean links (1), Overlay rechts (2)
    size = clean_image.size[0]
    stamped_clean = _stamp_number(clean_image, 1)
    stamped_overlay = _stamp_number(overlay_image, 2)
    combined = Image.new("RGB", (size * 2, size))
    combined.paste(stamped_clean, (0, 0))
    combined.paste(stamped_overlay, (size, 0))
    return combined, 3


def compose_grid(panels):
    """Setzt Panels als gleichgroße quadratische Kacheln in ein Grid.
    panels: Liste von (PIL.Image, nummer) Tupeln. nummer=0 heißt: schon gestempelt.
    Alle Kacheln gleich groß, automatisches Grid-Layout."""
    if not panels:
        return None

    tile_size = panels[0][0].size[1]  # Quadratgröße = Höhe des ersten Panels

    tiles = []
    for img, num in panels:
        scaled = img.resize((tile_size, tile_size))
        if num > 0:
            tiles.append(scaled)  # schon gestempelt von außen
        else:
            tiles.append(scaled)  # Hauptbild-Teile, schon gestempelt

    n = len(tiles)
    if n <= 2:
        cols = n
    elif n <= 4:
        cols = 2
    elif n <= 6:
        cols = 3
    else:
        cols = 4
    rows = (n + cols - 1) // cols

    grid = Image.new("RGB", (cols * tile_size, rows * tile_size), (255, 255, 255))
    for i, img in enumerate(tiles):
        col = i % cols
        row = i // cols
        grid.paste(img, (col * tile_size, row * tile_size))

    return grid


def fetch_image_direct(lat, lon, source_cfg, imagery_cfg, geometry_wkt=None, housenumber=None):
    """Lädt Bild als 3x3 Tile-Grid (XYZ) oder per WMS. Gibt zusammengesetztes Bild zurück."""
    if source_cfg["type"] == "wms":
        return fetch_image_wms(lat, lon, source_cfg, imagery_cfg, geometry_wkt=geometry_wkt, housenumber=housenumber)

    zoom = imagery_cfg["zoom"]
    cx, cy = latlon_to_tile(lat, lon, zoom)
    url_template = source_cfg["url"]

    tile_size = 256
    grid = 3
    combined = Image.new("RGB", (tile_size * grid, tile_size * grid))

    if shared.VERBOSE:
        print(f"  [VERBOSE] Tile-Grid 3x3 um ({cx},{cy}) bei zoom={zoom}")

    for dy in range(-1, 2):
        for dx in range(-1, 2):
            tx, ty = cx + dx, cy + dy
            url = url_template.format(z=zoom, x=tx, y=ty)
            if shared.VERBOSE:
                print(f"  [VERBOSE] Tile ({tx},{ty}): {url[:100]}…")
            resp = requests.get(url, timeout=imagery_cfg["tile_request_timeout"])
            resp.raise_for_status()
            tile = Image.open(io.BytesIO(resp.content))
            combined.paste(tile, ((dx + 1) * tile_size, (dy + 1) * tile_size))
            time.sleep(1.0 / imagery_cfg.get("tile_rate_limit", 2))

    clean = combined.resize((imagery_cfg["image_size"], imagery_cfg["image_size"]))
    composed, _ = compose_image(clean, geometry_wkt, housenumber, lat, lon, imagery_cfg)
    return composed


def fetch_image_wms(lat, lon, source_cfg, imagery_cfg, geometry_wkt=None, housenumber=None):
    """WMS GetMap Request mit BBox um lat/lon."""
    from owslib.wms import WebMapService

    radius_m = imagery_cfg.get("edge", 120) / 2
    radius_deg = radius_m / 111320.0
    bbox = (lon - radius_deg, lat - radius_deg, lon + radius_deg, lat + radius_deg)

    if shared.VERBOSE:
        print(f"  [VERBOSE] WMS: {source_cfg['url'][:100]}")
        print(f"  [VERBOSE] BBox: {bbox}")

    wms = WebMapService(source_cfg["url"], version="1.3.0")
    layer = source_cfg.get("layer") or list(wms.contents.keys())[0]
    if shared.VERBOSE:
        print(f"  [VERBOSE] WMS Layer: {layer}")

    response = wms.getmap(
        layers=[layer],
        srs="EPSG:4326",
        bbox=bbox,
        size=(imagery_cfg["image_size"], imagery_cfg["image_size"]),
        format="image/jpeg",
        timeout=imagery_cfg["tile_request_timeout"],
    )
    clean = Image.open(io.BytesIO(response.read()))
    composed, _ = compose_image(clean, geometry_wkt, housenumber, lat, lon, imagery_cfg)
    return composed


def fetch_image_wms_clean(lat, lon, source_cfg, imagery_cfg):
    """WMS GetMap Request – gibt sauberes Bild ohne Overlay zurück."""
    from owslib.wms import WebMapService

    radius_m = imagery_cfg.get("edge", 120) / 2
    radius_deg = radius_m / 111320.0
    bbox = (lon - radius_deg, lat - radius_deg, lon + radius_deg, lat + radius_deg)

    if shared.VERBOSE:
        print(f"  [VERBOSE] WMS clean: {source_cfg['url'][:100]}")
        print(f"  [VERBOSE] BBox: {bbox}")

    wms = WebMapService(source_cfg["url"], version="1.3.0")
    layer = source_cfg.get("layer") or list(wms.contents.keys())[0]

    response = wms.getmap(
        layers=[layer],
        srs="EPSG:4326",
        bbox=bbox,
        size=(imagery_cfg["image_size"], imagery_cfg["image_size"]),
        format="image/jpeg",
        timeout=imagery_cfg["tile_request_timeout"],
    )
    return Image.open(io.BytesIO(response.read()))


def fetch_image_direct_clean(lat, lon, source_cfg, imagery_cfg):
    """Lädt sauberes Bild (ohne Overlay) als 3x3 Tile-Grid (XYZ) oder per WMS."""
    if source_cfg["type"] == "wms":
        return fetch_image_wms_clean(lat, lon, source_cfg, imagery_cfg)

    zoom = imagery_cfg["zoom"]
    cx, cy = latlon_to_tile(lat, lon, zoom)
    url_template = source_cfg["url"]

    tile_size = 256
    grid = 3
    combined = Image.new("RGB", (tile_size * grid, tile_size * grid))

    if shared.VERBOSE:
        print(f"  [VERBOSE] Tile-Grid 3x3 clean um ({cx},{cy}) bei zoom={zoom}")

    for dy in range(-1, 2):
        for dx in range(-1, 2):
            tx, ty = cx + dx, cy + dy
            url = url_template.format(z=zoom, x=tx, y=ty)
            resp = requests.get(url, timeout=imagery_cfg["tile_request_timeout"])
            resp.raise_for_status()
            tile = Image.open(io.BytesIO(resp.content))
            combined.paste(tile, ((dx + 1) * tile_size, (dy + 1) * tile_size))
            time.sleep(1.0 / imagery_cfg.get("tile_rate_limit", 2))

    return combined.resize((imagery_cfg["image_size"], imagery_cfg["image_size"]))


def fetch_image_qgis(lat, lon, source_cfg, imagery_cfg, output_path, geometry_wkt=None, housenumber=None):
    """Führt PyQGIS-Script im Container aus. Rendert zwei Bilder (clean + overlay) nebeneinander."""
    radius = imagery_cfg.get("edge", 120) / 2
    size = imagery_cfg["image_size"]
    url = source_cfg["url"]
    layer_name = source_cfg.get("layer", "")
    src_type = source_cfg["type"]
    geom_wkt = geometry_wkt or ""
    hn = housenumber or ""

    script = f"""
import os, sys, pathlib

os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["XDG_RUNTIME_DIR"] = "/tmp/runtime-qgis"
os.environ["HOME"] = "/tmp/qgis-home"

for d in ["/tmp/qgis-home", "/tmp/qgis-home/.local/share/profiles/default", "/tmp/qgis-home/.local/share/profiles/default/fonts", "/tmp/oauth2-cache"]:
    pathlib.Path(d).mkdir(parents=True, exist_ok=True)
pathlib.Path("/tmp/runtime-qgis").mkdir(mode=0o700, parents=True, exist_ok=True)
os.chmod("/tmp/runtime-qgis", 0o700)

sys.path.insert(0, "/usr/share/qgis/python")
sys.path.insert(0, "/usr/share/qgis/python/plugins")

from qgis.core import *
from PyQt5.QtCore import QSize, Qt
from PyQt5.QtGui import QColor, QFont, QImage, QPainter

app = QgsApplication([], False)
app.setPrefixPath("/usr", True)
app.initQgis()

lat, lon = {lat}, {lon}
radius = {radius}
size = {size}
geom_wkt = "{geom_wkt}"
housenumber = "{hn}"

radius_deg = radius / 111320.0
xmin, ymin = lon - radius_deg, lat - radius_deg
xmax, ymax = lon + radius_deg, lat + radius_deg
extent = QgsRectangle(xmin, ymin, xmax, ymax)

if "{src_type}" == "wms":
    uri = "url={url}&layers={layer_name}&styles=&format=image/jpeg&crs=EPSG:4326&IgnoreGetMapUrl=1"
    sat = QgsRasterLayer(uri, "sat", "wms")
else:
    uri = "type=xyz&url={url}"
    sat = QgsRasterLayer(uri, "sat", "wms")

if not sat.isValid():
    print(f"FEHLER: Layer ungueltig. URI: {{uri}}", file=sys.stderr)
    sys.exit(1)

# ─── Render 1: Clean (rechts) ───
settings = QgsMapSettings()
settings.setLayers([sat])
settings.setExtent(extent)
settings.setOutputSize(QSize(size, size))
render = QgsMapRendererParallelJob(settings)
render.start()
render.waitForFinished()
img_clean = render.renderedImage()

# ─── Render 2: Mit Overlay (links) ───
layers = [sat]

if geom_wkt:
    vl = QgsVectorLayer("Polygon?crs=EPSG:4326", "building", "memory")
    pr = vl.dataProvider()
    pr.addAttributes([QgsField("hn", 10)])  # 10 = QVariant.String
    vl.updateFields()

    feat = QgsFeature(vl.fields())
    feat.setGeometry(QgsGeometry.fromWkt(geom_wkt))
    feat.setAttribute("hn", housenumber)
    pr.addFeatures([feat])
    vl.updateExtents()

    # Styling: rote Umrandung, 20% opacity Füllung
    symbol = QgsFillSymbol.createSimple({{}})
    symbol.setColor(QColor(255, 0, 0, 51))  # 20% opacity
    symbol.symbolLayer(0).setStrokeColor(QColor(255, 0, 0, 255))
    symbol.symbolLayer(0).setStrokeWidth(1.5)
    vl.setRenderer(QgsSingleSymbolRenderer(symbol))

    # Label mit Hausnummer
    label_settings = QgsPalLayerSettings()
    label_settings.fieldName = "hn"
    text_format = QgsTextFormat()
    text_format.setSize(12)
    text_format.setColor(QColor(255, 255, 255))
    buf = QgsTextBufferSettings()
    buf.setEnabled(True)
    buf.setSize(1.5)
    buf.setColor(QColor(0, 0, 0))
    text_format.setBuffer(buf)
    label_settings.setFormat(text_format)
    labeling = QgsVectorLayerSimpleLabeling(label_settings)
    vl.setLabeling(labeling)
    vl.setLabelsEnabled(True)

    QgsProject.instance().addMapLayer(vl, False)
    layers = [vl, sat]

settings2 = QgsMapSettings()
settings2.setLayers(layers)
settings2.setExtent(extent)
settings2.setOutputSize(QSize(size, size))
render2 = QgsMapRendererParallelJob(settings2)
render2.start()
render2.waitForFinished()
img_overlay = render2.renderedImage()

# ─── Zusammenkleben: Overlay links, Clean rechts ───
combined = QImage(size * 2, size, QImage.Format_RGB32)
painter = QPainter(combined)
painter.drawImage(0, 0, img_overlay)
painter.drawImage(size, 0, img_clean)
painter.end()

pathlib.Path("/data/qgis_output").mkdir(parents=True, exist_ok=True)
combined.save("/data/qgis_output/{output_path}")
print(f"OK: /data/qgis_output/{output_path}")
app.exitQgis()
"""
    result = subprocess.run(
        ["podman", "exec", "qgis", "python3", "-c", script],
        capture_output=True, text=True, timeout=120,
    )
    if shared.VERBOSE:
        if result.stdout.strip():
            print(f"  [VERBOSE] QGIS stdout: {result.stdout.strip()}")
        if result.stderr.strip():
            for line in result.stderr.strip().splitlines()[:10]:
                print(f"  [VERBOSE] QGIS stderr: {line}")
    if result.returncode != 0:
        raise RuntimeError(f"QGIS Fehler: {result.stderr}")

    local_path = Path("qgis_output") / output_path
    return Image.open(local_path)


def _stamp_number(image, number):
    """Stempelt eine Nummer oben links ins Bild (weißer Text, schwarzer Hintergrund)."""
    from PIL import ImageDraw, ImageFont

    img = image.copy()
    draw = ImageDraw.Draw(img)
    label = str(number)

    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 28)
    except (OSError, IOError):
        font = ImageFont.load_default()

    bbox = draw.textbbox((0, 0), label, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    pad = 6
    draw.rectangle([(4, 4), (4 + tw + pad * 2, 4 + th + pad * 2)], fill=(0, 0, 0, 200))
    draw.text((4 + pad, 4 + pad), label, fill=(255, 255, 255), font=font)
    return img


def _image_to_b64(image):
    """PIL Image → base64 JPEG string."""
    buf = io.BytesIO()
    image.save(buf, format="JPEG")
    return base64.b64encode(buf.getvalue()).decode()


def crop_building(clean_image, geometry_wkt, lat, lon, imagery_cfg):
    """Erstellt 1:1 Crop des Gebäudes auf weißer Leinwand. NICHT skalieren.
    Returns (crop_image, crop_info_dict) oder (None, None) wenn kein Polygon."""
    if not geometry_wkt:
        return None, None

    img_size = imagery_cfg["image_size"]
    radius_m = imagery_cfg.get("edge", 120) / 2

    # Pixel-Koordinaten des Polygons berechnen
    points = wkt_to_pixel_coords(geometry_wkt, lat, lon, radius_m, img_size)
    if not points:
        return None, None

    # Bounding Box mit großzügigem Padding
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    padding_px = 30
    x_min = max(0, min(xs) - padding_px)
    y_min = max(0, min(ys) - padding_px)
    x_max = min(img_size, max(xs) + padding_px)
    y_max = min(img_size, max(ys) + padding_px)

    # Crop ausschneiden (1:1, kein Resize)
    crop_region = clean_image.crop((x_min, y_min, x_max, y_max))
    crop_w, crop_h = crop_region.size

    # Auf weiße 768x768 Leinwand setzen, mittig
    canvas = Image.new("RGB", (img_size, img_size), (255, 255, 255))
    paste_x = (img_size - crop_w) // 2
    paste_y = (img_size - crop_h) // 2
    canvas.paste(crop_region, (paste_x, paste_y))

    # Meter pro Pixel berechnen (aus edge)
    edge = imagery_cfg.get("edge", 120)
    m_per_px = edge / img_size
    crop_m_w = round(crop_w * m_per_px, 1)
    crop_m_h = round(crop_h * m_per_px, 1)

    crop_info = {
        "crop_w": crop_m_w,
        "crop_h": crop_m_h,
    }
    return canvas, crop_info


def save_datasheet(image, plz, street, housenumber, osm_context, vision_result, config,
                    grid_labels=None, calibration_info=None):
    """Speichert Bild mit weißem Datenbereich darunter als Datenblatt-JPG."""
    from PIL import ImageDraw, ImageFont

    img_w, img_h = image.size
    questions = config["vision"]["questions"]
    imagery_cfg = config.get("imagery", {})

    # ─── Text umbrechen ───
    def wrap_text(text, font, max_width, draw):
        """Bricht Text um damit er in max_width passt. Gibt Liste von Zeilen zurück."""
        words = text.split()
        lines_out = []
        current = ""
        for word in words:
            test = f"{current} {word}".strip()
            bbox = draw.textbbox((0, 0), test, font=font)
            if bbox[2] > max_width and current:
                lines_out.append(current)
                current = word
            else:
                current = test
        if current:
            lines_out.append(current)
        return lines_out if lines_out else [""]

    # Dummy-Draw für Textmessung
    _dummy = Image.new("RGB", (1, 1))
    _draw = ImageDraw.Draw(_dummy)

    # ─── Daten sammeln ───
    raw_lines = []
    raw_lines.append(("title", f"{street} {housenumber}, {plz}"))
    raw_lines.append(("spacer", ""))

    # OSM-Daten
    if osm_context:
        raw_lines.append(("header", "OSM-Daten"))
        for k, v in osm_context.items():
            if v:
                raw_lines.append(("data", f"{k}: {v}"))
        raw_lines.append(("spacer", ""))

    # Vision-Fragen + Antworten
    if vision_result:
        raw_lines.append(("header", "Vision-Analyse"))
        for key, spec in questions.items():
            answer = vision_result.get(key, "–")
            cert = vision_result.get(f"{key}_certainty")
            cert_str = f"  (certainty: {cert})" if cert is not None else ""
            raw_lines.append(("question", f"Q: {spec['question']}"))
            raw_lines.append(("answer", f"A: {answer}{cert_str}"))

        # Berechnete Felder
        if "potential_kwp" in vision_result:
            raw_lines.append(("spacer", ""))
            raw_lines.append(("data", f"potential_kwp: {vision_result['potential_kwp']} kWp"))

    # Bildlegende
    legend_items = ["①  Satellitenbild (plain)", "②  Overlay (Gebäude markiert)"]
    next_num = 3
    if calibration_info:
        label = calibration_info.get("ref_label", "Kalibrierung")
        legend_items.append(f"③  {label}")
        next_num = 4
    if grid_labels:
        for label_text, num in grid_labels:
            circled = chr(0x2460 + num - 1) if num <= 20 else str(num)
            legend_items.append(f"{circled}  {label_text}")
    if legend_items:
        raw_lines.append(("spacer", ""))
        raw_lines.append(("header", "Bildlegende"))
        for item in legend_items:
            raw_lines.append(("data", item))

    # Metadaten
    raw_lines.append(("spacer", ""))
    raw_lines.append(("meta", f"Bildausschnitt: {imagery_cfg.get('edge', 120)}x{imagery_cfg.get('edge', 120)}m | Zoom: {imagery_cfg.get('zoom', 19)} | Modell: {config['vision']['model']}"))

    # ─── Font-Größen ───
    padding = 15
    text_area_width = img_w - padding * 2

    def get_font(size):
        try:
            return ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", size)
        except (OSError, IOError):
            try:
                return ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", size)
            except (OSError, IOError):
                return ImageFont.load_default()

    # Iterativ Font-Größe finden die passt
    for font_size in range(16, 7, -1):
        font = get_font(font_size)
        font_title = get_font(min(font_size + 6, 24))
        font_header = get_font(min(font_size + 3, 20))
        font_meta = get_font(max(8, font_size - 2))
        line_height = font_size + 6

        # Text umbrechen und Gesamthöhe berechnen
        lines = []
        for typ, text in raw_lines:
            if typ == "spacer":
                lines.append(("spacer", ""))
            elif typ == "title":
                for wl in wrap_text(text, font_title, text_area_width, _draw):
                    lines.append(("title", wl))
            elif typ == "header":
                lines.append(("header", text))
            elif typ == "question":
                for wl in wrap_text(text, font, text_area_width - 5, _draw):
                    lines.append(("question", wl))
            elif typ == "answer":
                for wl in wrap_text(text, font, text_area_width - 5, _draw):
                    lines.append(("answer", wl))
            elif typ == "meta":
                for wl in wrap_text(text, font_meta, text_area_width, _draw):
                    lines.append(("meta", wl))
            else:
                for wl in wrap_text(text, font, text_area_width, _draw):
                    lines.append(("data", wl))

        total_h = padding * 2
        for typ, _ in lines:
            if typ == "spacer":
                total_h += int(line_height * 0.5)
            elif typ == "title":
                total_h += int(line_height * 1.3)
            elif typ == "header":
                total_h += line_height + 4
            else:
                total_h += line_height

        if total_h <= img_h:
            break

    text_height = max(total_h, img_h)

    # ─── Bild zusammenbauen ───
    datasheet = Image.new("RGB", (img_w, img_h + text_height), (255, 255, 255))
    datasheet.paste(image, (0, 0))

    draw = ImageDraw.Draw(datasheet)
    draw.line([(0, img_h), (img_w, img_h)], fill=(180, 180, 180), width=2)

    y = img_h + padding
    for typ, text in lines:
        if typ == "spacer":
            y += int(line_height * 0.5)
            continue
        elif typ == "title":
            draw.text((padding, y), text, fill=(20, 20, 20), font=font_title)
            y += int(line_height * 1.3)
        elif typ == "header":
            draw.text((padding, y), text, fill=(80, 80, 80), font=font_header)
            y += line_height
            draw.line([(padding, y), (img_w - padding, y)], fill=(200, 200, 200), width=1)
            y += 4
        elif typ == "question":
            draw.text((padding + 5, y), text, fill=(100, 100, 100), font=font)
            y += line_height
        elif typ == "answer":
            draw.text((padding + 5, y), text, fill=(30, 30, 30), font=font)
            y += line_height
        elif typ == "meta":
            draw.text((padding, y), text, fill=(150, 150, 150), font=font_meta)
            y += line_height
        else:
            draw.text((padding, y), text, fill=(50, 50, 50), font=font)
            y += line_height

    # ─── Speichern ───
    safe_street = street.replace(" ", "_").replace("/", "_")
    safe_hn = housenumber.replace("/", "_")
    filename = f"{plz}_{safe_street}_{safe_hn}.jpg"

    out_dir = Path("output")
    out_dir.mkdir(exist_ok=True)
    filepath = out_dir / filename
    datasheet.save(str(filepath), "JPEG", quality=90)

    if shared.VERBOSE:
        print(f"  [VERBOSE] Datenblatt gespeichert: {filepath} ({datasheet.size[0]}x{datasheet.size[1]}px, font={font_size}px)")
