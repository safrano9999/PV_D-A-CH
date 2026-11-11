"""Bounded Overpass-to-CSV export, also usable without QGIS or the PV database."""

from __future__ import annotations

import argparse
import csv
import fnmatch
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from urllib.parse import urlsplit

import ijson
import requests


IDENTITY_COLUMNS = ("osm_type", "osm_id", "latitude", "longitude")
DEFAULT_COLUMNS = ("addr:street", "addr:housenumber", "addr:postcode", "addr:city")
DEFAULT_URL = "https://overpass-api.de/api/interpreter"
MAX_BYTES = 256 * 1024 * 1024
MAX_ROWS = 1_000_000


def overpass_url():
    url = os.environ.get("PV_DACH_OVERPASS_URL", DEFAULT_URL).strip()
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
        raise ValueError("PV_DACH_OVERPASS_URL must be an HTTP(S) endpoint without credentials or a fragment")
    return url


def export_directory():
    path = Path(os.environ.get("PV_DACH_OSM_EXPORT_DIR", "/data/exports"))
    if not path.is_absolute():
        raise ValueError("PV_DACH_OSM_EXPORT_DIR must be absolute")
    path.mkdir(parents=True, exist_ok=True)
    return path.resolve()


def spreadsheet_cell(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@", "\t", "\r", "\n")):
        return "'" + value
    return value


def extra_tag_columns(keys, reserved, spreadsheet_safe=True):
    """Keep raw keys for value lookup and give every CSV column a unique name."""
    names = set(reserved)
    columns = []
    for key in sorted(keys):
        name = spreadsheet_cell(key) if spreadsheet_safe else key
        while name in names or (name != key and name in keys):
            name = "osm:" + name
        names.add(name)
        columns.append((key, name))
    return columns


class OSMExport:
    """One validated export. Inputs never become code, paths, or arbitrary URLs."""

    def __init__(self, bbox, columns=None, filters=None, output="addresses.csv", spreadsheet_safe=True, complete_columns=False, housenumber_clear=1, mode="default"):
        if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
            raise ValueError("bbox must contain south, west, north, east")
        if any(isinstance(v, bool) for v in bbox):
            raise ValueError("bbox values must be numbers")
        self.bbox = tuple(float(v) for v in bbox)
        south, west, north, east = self.bbox
        if not all(math.isfinite(v) for v in self.bbox) or not (-90 <= south < north <= 90 and -180 <= west < east <= 180):
            raise ValueError("invalid bbox; split rectangles crossing the date line")
        if columns is not None and not isinstance(columns, (list, tuple)):
            raise ValueError("columns must be a list")
        if mode not in ("default", "full"):
            raise ValueError("mode must be default or full")
        self.mode = mode
        self.use_default_columns = columns is None
        self.columns = list(DEFAULT_COLUMNS if columns is None else columns)
        if not 1 <= len(self.columns) <= 128 or any(not isinstance(c, str) or not re.fullmatch(r"[A-Za-z0-9_:.-]+\*?", c) for c in self.columns):
            raise ValueError("columns must be 1–128 OSM tag names or prefix patterns such as addr:*")
        if any(c in IDENTITY_COLUMNS for c in self.columns):
            raise ValueError("OSM identity and coordinate columns are included automatically")
        self.complete_columns = complete_columns
        if type(complete_columns) is not bool:
            raise ValueError("complete_columns must be boolean")
        if complete_columns and any("*" in c for c in self.columns):
            raise ValueError("complete_columns requires explicit tag names")
        self.filters = {"addr:housenumber": "*"} if filters is None else filters
        if complete_columns and (filters is None or isinstance(filters, dict)):
            self.filters = {**dict.fromkeys(self.columns, "*"), **(filters or {})}
        if not isinstance(self.filters, dict) or not 1 <= len(self.filters) <= 32:
            raise ValueError("provide 1–32 tag filters")
        for key, value in self.filters.items():
            if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_:.-]{1,128}", key) or not isinstance(value, str) or len(value) > 256 or any(ord(c) < 32 for c in value):
                raise ValueError("invalid tag filter")
        if not isinstance(output, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}\.csv", output):
            raise ValueError("output must be a simple .csv filename, without directories")
        if type(spreadsheet_safe) is not bool:
            raise ValueError("spreadsheet_safe must be boolean")
        if type(housenumber_clear) is not int or housenumber_clear not in (0, 1):
            raise ValueError("housenumber_clear must be 0 or 1")
        self.housenumber_clear = housenumber_clear
        self.output = output
        self.spreadsheet_safe = spreadsheet_safe

    def query(self):
        selectors = "".join(
            f"[{json.dumps(k)}]" if v == "*" else f"[{json.dumps(k)}={json.dumps(v)}]"
            for k, v in sorted(self.filters.items())
        )
        bbox = ",".join(str(v) for v in self.bbox)
        return f"[out:json][timeout:120][maxsize:268435456];nwr{selectors}({bbox});out center tags;"

    def run(self, *, bundle_tags=False):
        directory = export_directory()
        destination = directory / self.output
        if destination.exists() or destination.is_symlink():
            raise FileExistsError("output already exists; choose another filename")
        query = self.query()
        with tempfile.TemporaryDirectory(prefix=".osm-", dir=directory) as scratch:
            scratch = Path(scratch)
            raw = scratch / "response.json"
            with requests.post(overpass_url(), data={"data": query}, headers={"User-Agent": "PV-D-A-CH CSV exporter"}, timeout=(10, 150), stream=True, allow_redirects=False) as response:
                response.raise_for_status()
                if response.status_code != 200:
                    raise RuntimeError(f"Overpass returned HTTP {response.status_code}")
                size = 0
                with raw.open("wb") as handle:
                    for chunk in response.iter_content(65536):
                        size += len(chunk)
                        if size > MAX_BYTES:
                            raise ValueError("Overpass response exceeds 256 MiB; use a smaller rectangle")
                        handle.write(chunk)
            # Reject partial Overpass results, even if the HTTP status was 200.
            with raw.open("rb") as handle:
                if any(ijson.items(handle, "remark")):
                    raise RuntimeError("Overpass reported an error; no CSV published")
            with raw.open("rb") as handle:
                if not any(prefix == "elements" and event == "start_array" for prefix, event, _ in ijson.parse(handle)):
                    raise ValueError("Overpass response has no elements array")
            with sqlite3.connect(scratch / "rows.sqlite") as db:
                db.execute("CREATE TABLE rows (kind TEXT, id INTEGER, lat REAL, lon REAL, tags TEXT, PRIMARY KEY(kind,id))")
                present = set()
                count = 0
                with raw.open("rb") as handle:
                    for element in ijson.items(handle, "elements.item", use_float=True):
                        kind, identifier = element.get("type"), element.get("id")
                        if kind not in {"node", "way", "relation"} or type(identifier) is not int:
                            raise ValueError("invalid OSM element")
                        tags = element.get("tags", {})
                        if self.complete_columns and any(not tags.get(key, "").strip() for key in self.columns):
                            continue
                        selected = tags if self.mode == "full" else {k: v for k, v in tags.items() if any(fnmatch.fnmatchcase(k, c) for c in self.columns)}
                        if any(not isinstance(v, str) for v in selected.values()):
                            raise ValueError("OSM tags must be strings")
                        present.update(selected)
                        if self.mode == "default" and len(present) > 512:
                            raise ValueError("more than 512 matching tag columns; narrow the selection")
                        location = element if kind == "node" else element.get("center", {})
                        lat, lon = location.get("lat"), location.get("lon")
                        if lat is not None and (not math.isfinite(float(lat)) or not -90 <= lat <= 90):
                            raise ValueError("invalid latitude")
                        if lon is not None and (not math.isfinite(float(lon)) or not -180 <= lon <= 180):
                            raise ValueError("invalid longitude")
                        count += db.execute("INSERT OR IGNORE INTO rows VALUES (?,?,?,?,?)", (kind, identifier, lat, lon, json.dumps(selected))).rowcount
                        if count > MAX_ROWS:
                            raise ValueError("more than one million rows; use a smaller rectangle")
                columns = list(dict.fromkeys(k for pattern in self.columns for k in (sorted(k for k in present if fnmatch.fnmatchcase(k, pattern)) if "*" in pattern else [pattern])))
                staged = scratch / "export.csv"
                with staged.open("w", newline="", encoding="utf-8") as handle:
                    writer = csv.writer(handle)
                    output_columns = columns.copy()
                    split_number = self.housenumber_clear and "addr:housenumber" in columns
                    if split_number:
                        if "housenumber_appendix" in columns:
                            raise ValueError("housenumber_appendix is a derived column; use housenumber_clear=0 to export the raw tag")
                        number_index = columns.index("addr:housenumber")
                        appendix_index = number_index + 1 if self.use_default_columns else len(columns)
                        output_columns.insert(appendix_index, "housenumber_appendix")
                    header = output_columns if self.complete_columns else [*IDENTITY_COLUMNS, *output_columns]
                    extras = []
                    if bundle_tags:
                        header = [*header, "_osm_extra_tags"]
                    elif self.mode == "full":
                        extras = extra_tag_columns(present.difference(columns), header, self.spreadsheet_safe)
                        header = [*header, *(name for _, name in extras)]
                    writer.writerow(header)
                    for kind, identifier, lat, lon, values in db.execute("SELECT * FROM rows ORDER BY kind,id"):
                        values = json.loads(values)
                        cells = [values.get(k, "") for k in columns]
                        if split_number:
                            number, appendix = re.fullmatch(r"([0-9]*)(.*)", cells[number_index].strip(), re.DOTALL).groups()
                            cells[number_index] = number
                            cells.insert(appendix_index, appendix.lstrip())
                        if bundle_tags:
                            cells.append(json.dumps({k: v for k, v in values.items() if k not in columns}, ensure_ascii=False))
                        elif extras:
                            cells.extend(values.get(k, "") for k, _ in extras)
                        if self.spreadsheet_safe:
                            cells = [spreadsheet_cell(v) for v in cells]
                        writer.writerow(cells if self.complete_columns else [kind, identifier, lat, lon, *cells])
                    handle.flush()
                    os.fsync(handle.fileno())
                # Atomic no-clobber publication; concurrent calls cannot overwrite files or symlinks.
                os.link(staged, destination)
        return {"status": "done", "path": str(destination), "rows": count, "columns": header, "bbox": self.bbox}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bbox", nargs=4, type=float, required=True, metavar=("SOUTH", "WEST", "NORTH", "EAST"))
    parser.add_argument("--columns", nargs="+")
    parser.add_argument("--filters", type=json.loads, default=None, help='JSON tag filters; "*" means tag exists')
    parser.add_argument("--output", default="addresses.csv")
    parser.add_argument("--housenumber-clear", type=int, choices=(0, 1), default=1)
    parser.add_argument("--mode", choices=("default", "full"), default="default")
    args = parser.parse_args()
    print(json.dumps(OSMExport(**vars(args)).run()))


if __name__ == "__main__":
    main()
