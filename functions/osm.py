"""OSM / Overpass: Adress-Import, Geometrie-Matching, Extra-Tags."""

import re
import time
from datetime import datetime, timezone

import requests
from sqlalchemy import text

import shared
from db import add_column, get_column_names


OVERPASS_HEADERS = {
    "Accept": "application/json",
    "User-Agent": "PV-D-A-CH OSM importer",
}


def parse_osm_extra_tags(config):
    """Liest [osm].extra_tags aus Config. Returns Liste von (osm_tag, db_column) Tupeln."""
    raw = config.get("osm", {}).get("extra_tags", "")
    if not raw:
        return []
    tags = [t.strip() for t in raw.split(",") if t.strip()]
    result = []
    for tag in tags:
        column = tag.replace(":", "_")
        if not shared.VALID_IDENTIFIER.fullmatch(column):
            raise ValueError(f"OSM tag cannot be used as a database column: {tag!r}")
        if (tag, column) not in result:
            result.append((tag, column))
    return result


def _clean_country(country):
    value = str(country or "").strip().upper()
    if value not in {"AT", "CH", "DE"}:
        raise ValueError(f"Unsupported country for OSM import: {country!r}")
    return value


def _clean_postcode(plz):
    value = str(plz or "").strip()
    if not value:
        raise ValueError("PLZ fehlt")
    if not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z *-]{0,31}", value):
        raise ValueError(f"Unsupported PLZ pattern for OSM import: {plz!r}")
    return value


def _overpass_escape(value):
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _overpass_selector(tag, value):
    if "*" in value:
        pattern = "^" + re.escape(value).replace(r"\*", ".*") + "$"
        return f'["{tag}"~"{_overpass_escape(pattern)}"]'
    return f'["{tag}"="{_overpass_escape(value)}"]'


def _summarize_overpass_error(response):
    text = response.text.strip()
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", " ", text)
    text = " ".join(text.split())
    return f" - {text[:500]}"


def _request_overpass(query, label):
    if shared.VERBOSE:
        print(f"  [VERBOSE] Overpass-URL: {shared.OVERPASS_URL}")
        print(f"  [VERBOSE] Query ({label}):\n{query}")

    try:
        resp = requests.post(
            shared.OVERPASS_URL,
            data={"data": query},
            headers=OVERPASS_HEADERS,
            timeout=120,
        )
        resp.raise_for_status()
    except requests.RequestException as e:
        detail = ""
        response = getattr(e, "response", None)
        if response is not None:
            detail = _summarize_overpass_error(response)
        raise RuntimeError(f"Overpass-Fehler ({label}): {e}{detail}") from e

    try:
        data = resp.json()
    except ValueError as e:
        raise RuntimeError(f"Overpass lieferte kein JSON ({label})") from e

    if shared.VERBOSE:
        print(f"  [VERBOSE] HTTP {resp.status_code}, {len(resp.content)} bytes")
    return data.get("elements", [])


def _split_osm_elements(elements):
    address_elements = []
    building_ways = []

    for el in elements:
        tags = el.get("tags", {})
        has_address = "addr:street" in tags and "addr:housenumber" in tags
        if has_address:
            address_elements.append(el)
        elif el["type"] == "way" and "building" in tags:
            building_ways.append(el)

    return address_elements, building_ways


def fetch_osm(plz, country):
    """Holt Adress-Elemente UND Gebäudepolygone aus Overpass."""
    country = _clean_country(country)
    plz = _clean_postcode(plz)
    area_selector = _overpass_selector("postal_code", plz)
    addr_selector = _overpass_selector("addr:postcode", plz)

    query = f"""[out:json][timeout:90];
area["ISO3166-1"="{country}"]->.country;
area{area_selector}(area.country)->.searchArea;
(
  node["addr:street"]["addr:housenumber"](area.searchArea);
  way["addr:street"]["addr:housenumber"](area.searchArea);
  way["building"](area.searchArea);
);
out geom meta;"""

    print(f"Overpass-Abfrage für PLZ {plz} ({country}) …")
    elements = _request_overpass(query, "postcode area")
    address_elements, building_ways = _split_osm_elements(elements)

    if not address_elements:
        fallback_query = f"""[out:json][timeout:90];
area["ISO3166-1"="{country}"]->.country;
(
  node{addr_selector}["addr:street"]["addr:housenumber"](area.country);
  way{addr_selector}["addr:street"]["addr:housenumber"](area.country);
);
out geom meta;"""
        print("Keine Adressen im PLZ-Gebiet gefunden, fallback über addr:postcode …")
        elements = _request_overpass(fallback_query, "addr:postcode fallback")
        address_elements, building_ways = _split_osm_elements(elements)

    if not elements:
        print(f"Keine Adressen für PLZ {plz} gefunden – übersprungen.")
        return [], []

    print(f"{len(address_elements)} Adressen + {len(building_ways)} Gebäudepolygone von Overpass erhalten.")
    if shared.VERBOSE:
        addr_nodes = sum(1 for e in address_elements if e["type"] == "node")
        addr_ways = sum(1 for e in address_elements if e["type"] == "way")
        print(f"  [VERBOSE] Adressen: {addr_nodes} Nodes, {addr_ways} Ways")
        print(f"  [VERBOSE] Gebäude-Ways (ohne Adresse): {len(building_ways)}")
    return address_elements, building_ways


def geom_to_wkt(el):
    """Extrahiert Polygon-WKT aus Overpass-Way-Geometry."""
    if el["type"] != "way":
        return None
    geom = el.get("geometry", [])
    if not geom:
        return None
    coords = ", ".join(f"{p['lon']} {p['lat']}" for p in geom)
    return f"POLYGON(({coords}))"


def point_in_polygon(lat, lon, geom_points):
    """Ray-Casting: prüft ob (lat, lon) innerhalb des Polygons liegt."""
    n = len(geom_points)
    inside = False
    j = n - 1
    for i in range(n):
        yi, xi = geom_points[i]["lat"], geom_points[i]["lon"]
        yj, xj = geom_points[j]["lat"], geom_points[j]["lon"]
        if ((yi > lat) != (yj > lat)) and (lon < (xj - xi) * (lat - yi) / (yj - yi) + xi):
            inside = not inside
        j = i
    return inside


def match_building_polygons(address_elements, building_ways):
    """Ordnet Adress-Nodes das Gebäudepolygon zu per Point-in-Polygon."""
    matches = {}
    nodes_without_geom = [el for el in address_elements if el["type"] == "node"]
    if not nodes_without_geom:
        return matches

    all_polygon_ways = list(building_ways)
    for el in address_elements:
        if el["type"] == "way" and el.get("geometry"):
            all_polygon_ways.append(el)

    if not all_polygon_ways:
        return matches

    if shared.VERBOSE:
        print(f"  [VERBOSE] Point-in-Polygon: {len(nodes_without_geom)} Nodes vs {len(all_polygon_ways)} Polygone")

    for node in nodes_without_geom:
        node_lat = node["lat"]
        node_lon = node["lon"]
        for bw in all_polygon_ways:
            geom = bw.get("geometry", [])
            if not geom:
                continue
            if point_in_polygon(node_lat, node_lon, geom):
                wkt = ", ".join(f"{p['lon']} {p['lat']}" for p in geom)
                matches[node["id"]] = f"POLYGON(({wkt}))"
                if shared.VERBOSE:
                    print(f"    [VERBOSE] Node {node['id']} → Way {bw['id']} ({len(geom)} pts)")
                break

    if shared.VERBOSE:
        print(f"  [VERBOSE] {len(matches)}/{len(nodes_without_geom)} Nodes mit Gebäudepolygon gematcht")
    return matches


def import_osm(engine, plz, country, address_elements, building_ways, config):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    extra_tags = parse_osm_extra_tags(config)
    neu, aktualisiert, skip_muell, skip_exists = 0, 0, 0, 0

    pip_matches = match_building_polygons(address_elements, building_ways)

    with engine.begin() as conn:
        existing_cols = get_column_names(conn)
        if "geometry" not in existing_cols:
            add_column(conn, "geometry", "TEXT NULL")
            print("Migration: Spalte 'geometry' (TEXT) hinzugefügt")
        if "osm_element_timestamp" not in existing_cols:
            add_column(conn, "osm_element_timestamp", "TIMESTAMP NULL")
            print("Migration: Spalte 'osm_element_timestamp' (DATETIME) hinzugefügt")
        if "imagery_timestamp" not in existing_cols:
            add_column(conn, "imagery_timestamp", "TIMESTAMP NULL")
            print("Migration: Spalte 'imagery_timestamp' (DATETIME) hinzugefügt")

        for el in address_elements:
            tags = el.get("tags", {})
            if el["type"] == "way":
                geom = el.get("geometry", [])
                if geom:
                    lat = sum(p["lat"] for p in geom) / len(geom)
                    lon = sum(p["lon"] for p in geom) / len(geom)
                else:
                    lat = el.get("center", {}).get("lat")
                    lon = el.get("center", {}).get("lon")
            else:
                lat = el.get("lat")
                lon = el.get("lon")

            address_id = f"{el['type']}/{el['id']}"
            street = tags.get("addr:street", "")[:255]
            housenumber = tags.get("addr:housenumber", "")[:50]
            city = tags.get("addr:city", "")[:100]
            record_plz = tags.get("addr:postcode", plz)[:32] or plz

            wkt = geom_to_wkt(el)
            if wkt is None and el["type"] == "node" and el["id"] in pip_matches:
                wkt = pip_matches[el["id"]]

            if el["type"] == "way":
                new_status = 1
            elif wkt:
                new_status = 0
            else:
                if shared.VERBOSE:
                    print(f"  [VERBOSE] SKIP (kein Polygon): {address_id}: {street} {housenumber}")
                skip_muell += 1
                continue

            osm_el_ts_raw = el.get("timestamp")
            osm_el_ts = datetime.fromisoformat(osm_el_ts_raw.replace("Z", "+00:00")).replace(tzinfo=None) if osm_el_ts_raw else None

            if shared.VERBOSE:
                extra_info = " ".join(f"{t}={tags.get(t, '-')}" for t, _ in extra_tags)
                geom_info = f"polygon={len(el.get('geometry', []))} pts" if el.get("geometry") else "pip"
                print(f"  [VERBOSE] {address_id} (s={new_status}): {street} {housenumber}, {city} | {geom_info} | {extra_info}")

            existing = conn.execute(
                text(f"SELECT address_id, status FROM {shared.table_name()} WHERE country = :country AND plz = :plz AND street = :street AND housenumber = :hn"),
                {"country": country, "plz": record_plz, "street": street, "hn": housenumber},
            ).fetchone()

            if existing:
                existing_aid, existing_status = existing
                if existing_status >= new_status:
                    if shared.VERBOSE:
                        print(f"    [VERBOSE] SKIP (bestehend {existing_aid} s={existing_status} >= neu s={new_status})")
                    skip_exists += 1
                    continue
                if shared.VERBOSE:
                    print(f"    [VERBOSE] UPGRADE: {existing_aid} (s={existing_status}) → {address_id} (s={new_status})")

                extra_set = "".join(f", {col}=:{col}" for _, col in extra_tags)
                extra_values = {}
                for osm_tag, col in extra_tags:
                    extra_values[col] = tags.get(osm_tag, "")[:255]

                params_update = {
                    "new_aid": address_id, "street": street, "hn": housenumber,
                    "city": city, "lat": lat, "lon": lon, "geom": wkt,
                    "ts": now, "osm_el_ts": osm_el_ts, "new_status": new_status,
                    "country": country, "plz": record_plz, "old_aid": existing_aid,
                }
                params_update.update(extra_values)
                conn.execute(
                    text(
                        f"UPDATE {shared.table_name()} SET address_id=:new_aid, street=:street, housenumber=:hn, city=:city"
                        f"{extra_set}, lat=:lat, lon=:lon, geometry=:geom, osm_timestamp=:ts,"
                        f" osm_element_timestamp=:osm_el_ts, status=:new_status"
                        f" WHERE country=:country AND plz=:plz AND address_id=:old_aid"
                    ),
                    params_update,
                )
                aktualisiert += 1
            else:
                extra_cols = "".join(f", {col}" for _, col in extra_tags)
                extra_vals = "".join(f", :{col}" for _, col in extra_tags)
                extra_values = {}
                for osm_tag, col in extra_tags:
                    extra_values[col] = tags.get(osm_tag, "")[:255]

                conn.execute(
                    text(
                        f"INSERT INTO {shared.table_name()} (country, plz, address_id, street, housenumber, city"
                        f"{extra_cols}, lat, lon, geometry, osm_timestamp, osm_element_timestamp, status) "
                        f"VALUES (:country, :plz, :aid, :street, :hn, :city"
                        f"{extra_vals}, :lat, :lon, :geom, :ts, :osm_el_ts, :new_status)"
                    ),
                    {
                        "country": country, "plz": record_plz, "aid": address_id,
                        "street": street, "hn": housenumber, "city": city,
                        **extra_values,
                        "lat": lat, "lon": lon, "geom": wkt,
                        "ts": now, "osm_el_ts": osm_el_ts, "new_status": new_status,
                    },
                )
                neu += 1

    print(f"{neu + aktualisiert} Adressen importiert ({neu} neu, {aktualisiert} upgrades), {skip_muell} Müll-Nodes, {skip_exists} Duplikate übersprungen")


def osm_import(engine, plz, country, config):
    """Backward-compatible entrypoint used by the WebUI streaming import."""
    address_elements, building_ways = fetch_osm(plz, country)
    return import_osm(engine, plz, country, address_elements, building_ways, config)
