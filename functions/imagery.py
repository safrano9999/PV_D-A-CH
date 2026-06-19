"""Image fetching, overlay, crop, datasheet generation."""

import base64
import io
import json
import math
import os
import shutil
import subprocess
import time
from pathlib import Path

import requests
from PIL import Image, ImageDraw, ImageFont
from sqlalchemy import text

import shared


# ─── Klasse Rafael ────────────────────────────────────────────────────

class Rafael:
    """Sammelt Bildelemente einer Adresse, baut Grid, Prompt, rendert Ergebnisse."""

    GRID_BORDER = 16

    def __init__(self, tile_size=768):
        self.tile_size = tile_size
        self.panels = []  # list of {"num": int, "image": PIL.Image, "label": str, "is_quarter": bool}
        self._counter = 0
        self._quarter_max = tile_size // 2 - self.GRID_BORDER

    def add(self, image, label):
        """Fügt ein Bildelement hinzu. Nummer wird automatisch vergeben.
        is_quarter wird anhand der Bildgröße bestimmt."""
        self._counter += 1
        w, h = image.size
        is_quarter = w <= self._quarter_max and h <= self._quarter_max
        self.panels.append({
            "num": self._counter,
            "image": image,
            "label": label,
            "is_quarter": is_quarter,
        })
        return self._counter, is_quarter

    def prompt_text(self):
        """Erzeugt den Erklärungstext für den Vision-Call."""
        lines = []
        for p in self.panels:
            lines.append(f"Bild {p['num']}: {p['label']}")
        return "\n".join(lines)

    def compose(self):
        """Baut das große Grid-Bild. Fulls = ganze Kachel, Quarters = 4er-Gruppen.
        Nummer wird auf jedes Bild geschrieben. Returns PIL.Image."""
        fulls = [p for p in self.panels if not p["is_quarter"]]
        quarters = [p for p in self.panels if p["is_quarter"]]

        # Quarters in 4er-Gruppen → jeweils eine Full-Kachel
        quarter_tiles = []
        for i in range(0, len(quarters), 4):
            batch = quarters[i:i+4]
            quarter_tiles.append(self._compose_quarter_tile(batch))

        all_tiles = []
        # Fulls: Nummer draufschreiben, auf tile_size bringen
        for p in fulls:
            tile = self._stamp_number(p["image"].copy(), p["num"])
            all_tiles.append(tile)
        all_tiles.extend(quarter_tiles)

        if not all_tiles:
            return None

        n = len(all_tiles)
        cols, rows = self._calc_layout(n)

        grid_w = cols * self.tile_size
        grid_h = rows * self.tile_size
        grid = Image.new("RGB", (grid_w, grid_h), (255, 255, 255))

        for idx, tile in enumerate(all_tiles):
            col = idx % cols
            row = idx // cols
            # Tile mittig in Kachel platzieren (falls kleiner als tile_size)
            tw, th = tile.size
            x = col * self.tile_size + (self.tile_size - tw) // 2
            y = row * self.tile_size + (self.tile_size - th) // 2
            grid.paste(tile, (x, y))

        return grid

    def render_results(self, grid_img, results, questions=None, metadata=None):
        """Rendert Antworten + Legende unter das Grid-Bild. Returns neues PIL.Image."""
        font, font_bold, font_small = self._get_fonts()
        img_w = grid_img.size[0]
        line_h = 22
        padding = 14

        # Antworten-Block
        answer_lines = []
        if results:
            for key, val in results.items():
                if key.endswith("_certainty"):
                    continue
                cert = results.get(f"{key}_certainty")
                cert_str = f"  (certainty: {cert})" if cert is not None else ""
                answer_lines.append(f"{key}: {val}{cert_str}")

        # Legende
        legend_lines = []
        for p in self.panels:
            legend_lines.append(f"{p['num']}: {p['label']}")

        meta_lines = []
        if metadata:
            if metadata.get("timestamp"):
                meta_lines.append(f"Zeit: {metadata['timestamp']}")
            if metadata.get("model"):
                meta_lines.append(f"Modell: {metadata['model']}")
            if metadata.get("map_source_name"):
                meta_lines.append(f"Kartenquelle: {metadata['map_source_name']}")
            if metadata.get("map_source_url"):
                meta_lines.extend(self._wrap_line(
                    f"URL: {metadata['map_source_url']}",
                    img_w - padding * 2,
                    font_small,
                ))

        total_lines = len(answer_lines) + len(legend_lines) + len(meta_lines) + 5
        block_h = padding + total_lines * line_h + padding

        new_h = grid_img.size[1] + block_h
        result_img = Image.new("RGB", (img_w, new_h), (245, 245, 245))
        result_img.paste(grid_img, (0, 0))

        draw = ImageDraw.Draw(result_img)
        y_start = grid_img.size[1]
        draw.line([(0, y_start), (img_w, y_start)], fill=(180, 180, 180), width=2)

        y = y_start + padding

        # Antworten
        if answer_lines:
            draw.text((padding, y), "Ergebnisse", fill=(40, 40, 40), font=font_bold)
            y += line_h
            for line in answer_lines:
                draw.text((padding, y), line, fill=(60, 60, 60), font=font_small)
                y += line_h

        y += line_h // 2

        # Legende
        draw.text((padding, y), "Legende", fill=(40, 40, 40), font=font_bold)
        y += line_h
        for line in legend_lines:
            num_str = line.split(":")[0]
            rest = ":".join(line.split(":")[1:])
            draw.text((padding, y), f"{num_str}:", fill=(255, 50, 50), font=font_bold)
            draw.text((padding + 30, y), rest.strip(), fill=(60, 60, 60), font=font_small)
            y += line_h

        if meta_lines:
            y += line_h // 2
            draw.text((padding, y), "Metadaten", fill=(40, 40, 40), font=font_bold)
            y += line_h
            for line in meta_lines:
                draw.text((padding, y), line, fill=(60, 60, 60), font=font_small)
                y += line_h

        return result_img

    # ── Private Helpers ───────────────────────────────────────────────

    def _compose_quarter_tile(self, batch):
        """Setzt bis zu 4 Quarters in eine tile_size x tile_size Kachel."""
        half = self.tile_size // 2
        qsize = half - self.GRID_BORDER
        canvas = Image.new("RGB", (self.tile_size, self.tile_size), (255, 255, 255))
        draw = ImageDraw.Draw(canvas)

        # Grid-Linien
        draw.line([(half, 0), (half, self.tile_size)], fill=(200, 200, 200), width=self.GRID_BORDER)
        draw.line([(0, half), (self.tile_size, half)], fill=(200, 200, 200), width=self.GRID_BORDER)

        positions = [
            (self.GRID_BORDER // 2, self.GRID_BORDER // 2),
            (half + self.GRID_BORDER // 2, self.GRID_BORDER // 2),
            (self.GRID_BORDER // 2, half + self.GRID_BORDER // 2),
            (half + self.GRID_BORDER // 2, half + self.GRID_BORDER // 2),
        ]

        for idx, p in enumerate(batch):
            if idx >= 4:
                break
            px, py = positions[idx]
            img = p["image"]
            cw, ch = img.size
            offset_x = px + (qsize - cw) // 2
            offset_y = py + (qsize - ch) // 2
            canvas.paste(img, (offset_x, offset_y))
            self._stamp_number_at(canvas, p["num"], px + 4, py + 2)

        return canvas

    def _stamp_number(self, image, num):
        """Schreibt Nummer oben links aufs Bild."""
        draw = ImageDraw.Draw(image)
        font = self._get_number_font()
        txt = str(num)
        bbox = draw.textbbox((0, 0), txt, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        draw.rectangle([(6, 4), (6 + tw + 12, 4 + th + 8)], fill=(0, 0, 0))
        draw.text((12, 8), txt, fill=(255, 80, 80), font=font)
        return image

    def _stamp_number_at(self, image, num, x, y):
        """Schreibt Nummer an bestimmte Position."""
        draw = ImageDraw.Draw(image)
        font = self._get_number_font()
        txt = str(num)
        bbox = draw.textbbox((0, 0), txt, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        draw.rectangle([(x, y), (x + tw + 12, y + th + 8)], fill=(0, 0, 0))
        draw.text((x + 6, y + 4), txt, fill=(255, 80, 80), font=font)

    def _get_number_font(self):
        try:
            return ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 36)
        except (OSError, IOError):
            return ImageFont.load_default()

    def _get_fonts(self):
        try:
            font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 14)
            font_bold = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 14)
            font_small = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 12)
        except (OSError, IOError):
            font = ImageFont.load_default()
            font_bold = font
            font_small = font
        return font, font_bold, font_small

    def _wrap_line(self, text, max_width, font):
        dummy = Image.new("RGB", (1, 1))
        draw = ImageDraw.Draw(dummy)
        words = text.split()
        lines = []
        current = ""
        for word in words:
            candidate = f"{current} {word}".strip()
            bbox = draw.textbbox((0, 0), candidate, font=font)
            if bbox[2] > max_width and current:
                lines.append(current)
                current = word
            else:
                current = candidate
        if current:
            lines.append(current)
        return lines or [text]

    def _calc_layout(self, n):
        """Berechnet cols x rows für n Kacheln. Leicht breit (Richtung 16:9)."""
        if n <= 1:
            return 1, 1
        if n <= 2:
            return 2, 1
        if n <= 4:
            return 2, 2
        if n <= 6:
            return 3, 2
        if n <= 9:
            return 3, 3
        cols = 4
        rows = math.ceil(n / cols)
        return cols, rows


def validate_imagery_config(imagery_cfg):
    """Prüft imagery-Config: edge muss vorhanden sein, overlay/double konsistent."""
    edge = imagery_cfg.get("edge")
    if edge is None:
        print("WARNUNG: [imagery].edge fehlt, verwende Default 120m")
    if imagery_cfg.get("double", False) and not imagery_cfg.get("overlay", False):
        print("WARNUNG: double=true ohne overlay=true hat keinen Effekt")


def detect_source():
    """Auto-Detection: qgis verfügbar und funktionsfähig? Sonst direct."""
    if os.environ.get("PV_DACH_QGIS_URL", "").strip():
        if shared.VERBOSE:
            print("  [VERBOSE] Auto-Detection: PV_DACH_QGIS_URL gesetzt -> qgis")
        return "qgis"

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

    qgis_host = os.environ.get("QGIS_TS_HOSTNAME", "qgis")
    qgis_user = os.environ.get("QGIS_TS_USER", "root")
    if shutil.which("tailscale"):
        try:
            test = subprocess.run(
                ["tailscale", "ssh", f"{qgis_user}@{qgis_host}", "python3", "-c", "print('ok')"],
                capture_output=True, text=True, timeout=10,
            )
            if test.returncode == 0 and "ok" in test.stdout:
                if shared.VERBOSE:
                    print(f"  [VERBOSE] Auto-Detection: QGIS via tailscale ssh {qgis_user}@{qgis_host}")
                return "qgis"
            elif shared.VERBOSE:
                preview = test.stderr.strip().splitlines()[:3]
                print(f"  [VERBOSE] Tailscale-QGIS nicht verfügbar → {' | '.join(preview)}")
        except (FileNotFoundError, subprocess.TimeoutExpired):
            if shared.VERBOSE:
                print("  [VERBOSE] Tailscale-QGIS nicht erreichbar")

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
    """Führt PyQGIS-Script lokal oder via podman/docker aus. Rendert zwei Bilder (clean + overlay) nebeneinander."""
    radius = imagery_cfg.get("edge", 120) / 2
    size = imagery_cfg["image_size"]
    url = source_cfg["url"]
    layer_name = source_cfg.get("layer", "")
    src_type = source_cfg["type"]
    geom_wkt = geometry_wkt or ""
    hn = housenumber or ""

    webhook_url = os.environ.get("PV_DACH_QGIS_URL", "").strip()
    if webhook_url:
        return _fetch_image_qgis_webhook(
            webhook_url,
            {
                "lat": lat,
                "lon": lon,
                "radius": radius,
                "size": size,
                "source_url": url,
                "layer_name": layer_name,
                "source_type": src_type,
                "geometry_wkt": geom_wkt,
                "housenumber": hn,
                "output_name": output_path,
            },
        )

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
import base64
try:
    from qgis.PyQt.QtCore import QByteArray, QBuffer, QIODevice, QSize, Qt
    from qgis.PyQt.QtGui import QColor, QFont, QImage, QPainter
except ImportError:
    from PyQt5.QtCore import QByteArray, QBuffer, QIODevice, QSize, Qt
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
image_format = getattr(QImage, "Format_RGB32", QImage.Format.Format_RGB32)
combined = QImage(size * 2, size, image_format)
painter = QPainter(combined)
painter.drawImage(0, 0, img_overlay)
painter.drawImage(size, 0, img_clean)
painter.end()

pathlib.Path("/data/qgis_output").mkdir(parents=True, exist_ok=True)
combined.save("/data/qgis_output/{output_path}")
payload = QByteArray()
buffer = QBuffer(payload)
write_only = getattr(QIODevice, "WriteOnly", QIODevice.OpenModeFlag.WriteOnly)
buffer.open(write_only)
combined.save(buffer, "PNG")
print("PV_QGIS_IMAGE_BASE64:" + base64.b64encode(bytes(payload)).decode("ascii"))
print(f"OK: /data/qgis_output/{output_path}")
app.exitQgis()
"""
    result = _run_qgis_script(script)
    if shared.VERBOSE:
        if result.stdout.strip():
            print(f"  [VERBOSE] QGIS stdout: {result.stdout.strip()}")
        if result.stderr.strip():
            for line in result.stderr.strip().splitlines()[:10]:
                print(f"  [VERBOSE] QGIS stderr: {line}")
    if result.returncode != 0:
        raise RuntimeError(f"QGIS Fehler: {result.stderr}")

    for line in result.stdout.splitlines():
        if line.startswith("PV_QGIS_IMAGE_BASE64:"):
            payload = line.split(":", 1)[1].strip()
            return Image.open(io.BytesIO(base64.b64decode(payload)))

    local_path = Path("qgis_output") / output_path
    return Image.open(local_path)


def _fetch_image_qgis_webhook(base_url, payload):
    """Render through the optional QGIS container webhook."""
    token = os.environ.get("PV_DACH_QGIS_WEBHOOK_TOKEN", "").strip()
    if not token:
        raise RuntimeError("PV_DACH_QGIS_WEBHOOK_TOKEN is required for remote QGIS.")

    endpoint = base_url.rstrip("/")
    if not endpoint.endswith("/hooks/pv-dach-render"):
        endpoint = f"{endpoint}/hooks/pv-dach-render"
    response = requests.post(
        endpoint,
        json=payload,
        headers={"Authorization": f"Bearer {token}"},
        timeout=120,
    )
    if not response.ok:
        raise RuntimeError(
            f"QGIS webhook returned HTTP {response.status_code}: {response.text.strip()}"
        )
    try:
        result = response.json()
    except ValueError as exc:
        result = None
        for line in reversed(response.text.splitlines()):
            try:
                result = json.loads(line)
                break
            except ValueError:
                continue
        if result is None:
            raise RuntimeError("QGIS webhook returned invalid JSON.") from exc
    if not result.get("ok") or not result.get("image_base64"):
        raise RuntimeError(result.get("error") or "QGIS webhook returned no image.")
    image = Image.open(io.BytesIO(base64.b64decode(result["image_base64"])))
    image.load()
    return image


def _run_qgis_script(script):
    """Run embedded PyQGIS script locally, via tailscale ssh, podman, or docker."""
    qgis_host = os.environ.get("QGIS_TS_HOSTNAME", "qgis")
    qgis_user = os.environ.get("QGIS_TS_USER", "root")
    commands = [
        (["python3", "-c", script], None),
        (["podman", "exec", "qgis", "python3", "-c", script], None),
        (["docker", "exec", "qgis", "python3", "-c", script], None),
        ([
            "tailscale", "ssh", f"{qgis_user}@{qgis_host}",
            "env", "PYTHONPATH=/usr/share/qgis/python", "python3", "-"
        ], script),
    ]

    last_result = None
    last_error = None

    for cmd, stdin in commands:
        try:
            result = subprocess.run(
                cmd,
                input=stdin,
                capture_output=True,
                text=True,
                timeout=120,
            )
            if result.returncode == 0:
                if shared.VERBOSE:
                    print(f"  [VERBOSE] QGIS-Runner OK: {' '.join(cmd[:3])}")
                return result
            last_result = result
            if shared.VERBOSE:
                stderr = result.stderr.strip().splitlines()[:5]
                preview = " | ".join(stderr) if stderr else "ohne stderr"
                print(f"  [VERBOSE] QGIS-Runner fehlgeschlagen: {' '.join(cmd[:3])} → {preview}")
        except FileNotFoundError as e:
            last_error = e
            if shared.VERBOSE:
                print(f"  [VERBOSE] QGIS-Runner nicht gefunden: {' '.join(cmd[:2])}")

    if last_result is not None:
        return last_result
    raise RuntimeError(f"Kein QGIS-Runner verfügbar: {last_error}")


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


def crop_building_raw(clean_image, geometry_wkt, lat, lon, imagery_cfg):
    """Erstellt 1:1 Crop des Gebäudes, RAW ohne Canvas. NICHT skalieren.
    Returns (crop_region, crop_info_dict) oder (None, None) wenn kein Polygon.
    crop_info enthält auch 'crop_w_px' und 'crop_h_px' in Pixeln."""
    if not geometry_wkt:
        return None, None

    img_size = imagery_cfg["image_size"]
    radius_m = imagery_cfg.get("edge", 120) / 2

    points = wkt_to_pixel_coords(geometry_wkt, lat, lon, radius_m, img_size)
    if not points:
        return None, None

    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    padding_px = 30
    x_min = max(0, min(xs) - padding_px)
    y_min = max(0, min(ys) - padding_px)
    x_max = min(img_size, max(xs) + padding_px)
    y_max = min(img_size, max(ys) + padding_px)

    crop_region = clean_image.crop((x_min, y_min, x_max, y_max))
    crop_w, crop_h = crop_region.size

    edge = imagery_cfg.get("edge", 120)
    m_per_px = edge / img_size

    crop_info = {
        "crop_w": round(crop_w * m_per_px, 1),
        "crop_h": round(crop_h * m_per_px, 1),
        "crop_w_px": crop_w,
        "crop_h_px": crop_h,
    }
    return crop_region, crop_info


def crop_building(clean_image, geometry_wkt, lat, lon, imagery_cfg):
    """Erstellt 1:1 Crop auf weißer Leinwand (legacy). NICHT skalieren.
    Returns (crop_image, crop_info_dict) oder (None, None) wenn kein Polygon."""
    crop_region, crop_info = crop_building_raw(clean_image, geometry_wkt, lat, lon, imagery_cfg)
    if crop_region is None:
        return None, None

    img_size = imagery_cfg["image_size"]
    crop_w, crop_h = crop_region.size
    canvas = Image.new("RGB", (img_size, img_size), (255, 255, 255))
    paste_x = (img_size - crop_w) // 2
    paste_y = (img_size - crop_h) // 2
    canvas.paste(crop_region, (paste_x, paste_y))
    return canvas, crop_info


def is_quarter(crop_info, imagery_cfg, grid_border=16):
    """Prüft ob ein Crop in ein Viertel des Hauptbilds passt.
    Returns True wenn beide Seiten <= (image_size/2 - grid_border)."""
    if not crop_info:
        return False
    img_size = imagery_cfg["image_size"]
    max_side = img_size // 2 - grid_border
    return crop_info["crop_w_px"] <= max_side and crop_info["crop_h_px"] <= max_side


def compose_quarter_grid(crops, imagery_cfg, grid_border=16):
    """Setzt bis zu 4 raw Crops nummeriert in ein 2x2 Grid auf image_size x image_size Canvas.
    crops: list of (crop_region_PIL, number_int, label_str)
    Nummer wird oben links aufs Crop geschrieben.
    Returns grid_image (PIL). Leere Kacheln bleiben weiß."""
    from PIL import ImageDraw, ImageFont

    img_size = imagery_cfg["image_size"]
    half = img_size // 2
    quarter_size = half - grid_border

    canvas = Image.new("RGB", (img_size, img_size), (255, 255, 255))
    draw = ImageDraw.Draw(canvas)

    # Grid-Linien
    draw.line([(half, 0), (half, img_size)], fill=(180, 180, 180), width=grid_border)
    draw.line([(0, half), (img_size, half)], fill=(180, 180, 180), width=grid_border)

    positions = [
        (grid_border // 2, grid_border // 2),                  # oben links
        (half + grid_border // 2, grid_border // 2),            # oben rechts
        (grid_border // 2, half + grid_border // 2),            # unten links
        (half + grid_border // 2, half + grid_border // 2),     # unten rechts
    ]

    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 28)
    except (OSError, IOError):
        font = ImageFont.load_default()

    for idx, (crop_img, num, _label) in enumerate(crops[:4]):
        if crop_img is None:
            continue
        px, py = positions[idx]
        cw, ch = crop_img.size
        # Mittig in der Kachel platzieren
        offset_x = px + (quarter_size - cw) // 2
        offset_y = py + (quarter_size - ch) // 2
        canvas.paste(crop_img, (offset_x, offset_y))

        # Nummer oben links in die Kachel
        draw.text((px + 4, py + 2), str(num), fill=(255, 50, 50), font=font)

    return canvas


def render_legend(grid_image, legend_entries, imagery_cfg):
    """Rendert Legende unter das Grid-Bild.
    legend_entries: list of (number_int, label_str)
    Returns neues Bild (breiter bleibt gleich, höher wird's)."""
    from PIL import ImageDraw, ImageFont

    img_w = grid_image.size[0]

    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 16)
        font_bold = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 16)
    except (OSError, IOError):
        font = ImageFont.load_default()
        font_bold = font

    # Legendenhöhe berechnen
    line_height = 24
    padding = 12
    legend_h = padding + len(legend_entries) * line_height + padding

    # Neues Bild: Grid + Legende
    new_h = grid_image.size[1] + legend_h
    result = Image.new("RGB", (img_w, new_h), (245, 245, 245))
    result.paste(grid_image, (0, 0))

    draw = ImageDraw.Draw(result)
    # Trennlinie
    y_start = grid_image.size[1]
    draw.line([(0, y_start), (img_w, y_start)], fill=(180, 180, 180), width=2)

    y = y_start + padding
    for num, label in legend_entries:
        draw.text((padding, y), f"{num}:", fill=(255, 50, 50), font=font_bold)
        draw.text((padding + 30, y), label, fill=(60, 60, 60), font=font)
        y += line_height

    return result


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
