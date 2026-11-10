#!/usr/bin/env python3
"""Render one PV D-A-CH image request with the local PyQGIS runtime."""

import base64
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlencode


REQUEST_ENV = "PV_DACH_QGIS_REQUEST_FILE"


def _output_dir():
    configured = os.environ.get("PV_DACH_QGIS_OUTPUT_DIR", "").strip()
    return Path(configured) if configured else Path.cwd() / "qgis_output"


def _number(payload, key, minimum, maximum):
    try:
        value = float(payload[key])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"invalid {key}") from exc
    if not minimum <= value <= maximum:
        raise ValueError(f"{key} outside allowed range")
    return value


def _text(payload, key, maximum, required=False):
    value = str(payload.get(key, "")).strip()
    if required and not value:
        raise ValueError(f"missing {key}")
    if len(value) > maximum:
        raise ValueError(f"{key} is too long")
    return value


def _load_request():
    if sys.argv[1:] == ["--stdin"]:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            raise ValueError("request must be a JSON object")
        return payload
    request_file = os.environ.get(REQUEST_ENV, "").strip()
    if not request_file:
        raise ValueError(f"missing {REQUEST_ENV}")
    payload = json.loads(Path(request_file).read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("request must be a JSON object")
    return payload


def _render(payload):
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    os.environ["XDG_RUNTIME_DIR"] = "/tmp/runtime-qgis"
    os.environ["XDG_CONFIG_HOME"] = "/tmp/qgis-home/config"
    os.environ["XDG_CACHE_HOME"] = "/tmp/qgis-home/cache"

    for directory in (
        "/tmp/qgis-home",
        "/tmp/qgis-home/.local/share/profiles/default",
        "/tmp/qgis-home/.local/share/profiles/default/fonts",
        "/tmp/oauth2-cache",
    ):
        Path(directory).mkdir(parents=True, exist_ok=True)
    Path("/tmp/runtime-qgis").mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod("/tmp/runtime-qgis", 0o700)

    sys.path.insert(0, "/usr/share/qgis/python")
    sys.path.insert(0, "/usr/share/qgis/python/plugins")

    from qgis.core import (  # pylint: disable=import-error,import-outside-toplevel
        QgsApplication,
        QgsFeature,
        QgsField,
        QgsFillSymbol,
        QgsGeometry,
        QgsMapRendererParallelJob,
        QgsMapSettings,
        QgsPalLayerSettings,
        QgsProject,
        QgsRasterLayer,
        QgsRectangle,
        QgsSingleSymbolRenderer,
        QgsTextBufferSettings,
        QgsTextFormat,
        QgsVectorLayer,
        QgsVectorLayerSimpleLabeling,
    )
    from qgis.PyQt.QtCore import QByteArray, QBuffer, QIODevice, QSize, QMetaType  # pylint: disable=import-error,import-outside-toplevel
    from qgis.PyQt.QtGui import QColor, QImage, QPainter  # pylint: disable=import-error,import-outside-toplevel

    lat = _number(payload, "lat", -90, 90)
    lon = _number(payload, "lon", -180, 180)
    radius = _number(payload, "radius", 1, 5000)
    size = int(_number(payload, "size", 64, 4096))
    source_type = _text(payload, "source_type", 16, required=True).lower()
    if source_type not in {"wms", "xyz"}:
        raise ValueError("source_type must be wms or xyz")
    source_url = _text(payload, "source_url", 8192, required=True)
    if not source_url.startswith(("http://", "https://")):
        raise ValueError("source_url must use http or https")
    import tomllib
    sources = tomllib.loads(Path("map_sources.toml").read_text(encoding="utf-8"))
    approved = [sources.get("default", {})]
    approved.extend(sources.get("land", {}).values())
    approved.extend(sources.get("plz", {}).values())
    if source_url not in {entry.get("url") for entry in approved}:
        raise ValueError("source_url must match an operator-configured map source")
    layer_name = _text(payload, "layer_name", 1024)
    geometry_wkt = _text(payload, "geometry_wkt", 2_000_000)
    housenumber = _text(payload, "housenumber", 128)
    output_name = _text(payload, "output_name", 128, required=True)
    import re
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.png", output_name):
        raise ValueError("output_name must be a simple PNG filename")

    app = QgsApplication([], False)
    app.setPrefixPath("/usr", True)
    app.initQgis()
    try:
        radius_deg = radius / 111320.0
        extent = QgsRectangle(
            lon - radius_deg,
            lat - radius_deg,
            lon + radius_deg,
            lat + radius_deg,
        )

        if source_type == "wms":
            uri = urlencode({"url": source_url, "layers": layer_name, "styles": "", "format": "image/jpeg",
                             "crs": "EPSG:4326", "IgnoreGetMapUrl": "1"})
        else:
            uri = urlencode({"type": "xyz", "url": source_url})
        satellite = QgsRasterLayer(uri, "sat", "wms")
        if not satellite.isValid():
            raise RuntimeError("QGIS raster layer is invalid")

        clean_settings = QgsMapSettings()
        clean_settings.setLayers([satellite])
        clean_settings.setExtent(extent)
        clean_settings.setOutputSize(QSize(size, size))
        clean_job = QgsMapRendererParallelJob(clean_settings)
        clean_job.start()
        clean_job.waitForFinished()
        clean_image = clean_job.renderedImage()

        layers = [satellite]
        if geometry_wkt:
            vector = QgsVectorLayer("Polygon?crs=EPSG:4326", "building", "memory")
            provider = vector.dataProvider()
            provider.addAttributes([QgsField("hn", QMetaType.Type.QString)])
            vector.updateFields()

            feature = QgsFeature(vector.fields())
            feature.setGeometry(QgsGeometry.fromWkt(geometry_wkt))
            feature.setAttribute("hn", housenumber)
            provider.addFeatures([feature])
            vector.updateExtents()

            symbol = QgsFillSymbol.createSimple({})
            symbol.setColor(QColor(255, 0, 0, 51))
            symbol.symbolLayer(0).setStrokeColor(QColor(255, 0, 0, 255))
            symbol.symbolLayer(0).setStrokeWidth(1.5)
            vector.setRenderer(QgsSingleSymbolRenderer(symbol))

            labels = QgsPalLayerSettings()
            labels.fieldName = "hn"
            text_format = QgsTextFormat()
            text_format.setSize(12)
            text_format.setColor(QColor(255, 255, 255))
            buffer_settings = QgsTextBufferSettings()
            buffer_settings.setEnabled(True)
            buffer_settings.setSize(1.5)
            buffer_settings.setColor(QColor(0, 0, 0))
            text_format.setBuffer(buffer_settings)
            labels.setFormat(text_format)
            vector.setLabeling(QgsVectorLayerSimpleLabeling(labels))
            vector.setLabelsEnabled(True)
            QgsProject.instance().addMapLayer(vector, False)
            layers = [vector, satellite]

        overlay_settings = QgsMapSettings()
        overlay_settings.setLayers(layers)
        overlay_settings.setExtent(extent)
        overlay_settings.setOutputSize(QSize(size, size))
        overlay_job = QgsMapRendererParallelJob(overlay_settings)
        overlay_job.start()
        overlay_job.waitForFinished()
        overlay_image = overlay_job.renderedImage()

        image_format = getattr(QImage, "Format_RGB32", QImage.Format.Format_RGB32)
        combined = QImage(size * 2, size, image_format)
        painter = QPainter(combined)
        painter.drawImage(0, 0, overlay_image)
        painter.drawImage(size, 0, clean_image)
        painter.end()

        output_dir = _output_dir()
        output_dir.mkdir(parents=True, exist_ok=True)
        # Refuse pre-existing paths, including symlinks, rather than following them.
        output_path = output_dir / output_name
        encoded = QByteArray()
        buffer = QBuffer(encoded)
        write_only = getattr(QIODevice, "WriteOnly", QIODevice.OpenModeFlag.WriteOnly)
        buffer.open(write_only)
        if not combined.save(buffer, "PNG"):
            raise RuntimeError("PNG encoding failed")
        with output_path.open("xb") as handle:
            handle.write(bytes(encoded))
        return {
            "ok": True,
            "image_base64": base64.b64encode(bytes(encoded)).decode("ascii"),
            "path": str(output_dir / output_name),
        }
    finally:
        QgsProject.instance().clear()
        app.exitQgis()


def main():
    saved_stdout = os.dup(1)
    saved_stderr = os.dup(2)
    null_fd = os.open(os.devnull, os.O_WRONLY)
    error = None
    try:
        os.dup2(null_fd, 1)
        os.dup2(null_fd, 2)
        result = _render(_load_request())
    except Exception as exc:  # webhook maps a non-zero exit to HTTP 500
        error = exc
        result = None
    finally:
        os.dup2(saved_stdout, 1)
        os.dup2(saved_stderr, 2)
        os.close(saved_stdout)
        os.close(saved_stderr)
        os.close(null_fd)

    if error is not None:
        print(json.dumps({"ok": False, "error": str(error)}), file=sys.stderr)
        return 1
    print(json.dumps(result, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
