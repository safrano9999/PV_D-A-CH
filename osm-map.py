"""Isolated PyQGIS print render. Reads one MCP payload from stdin."""
import configparser
import fcntl
import csv
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import requests
from urllib.parse import urlencode

os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, str(Path(__file__).resolve().parent / "functions"))
from osm_export import DEFAULT_COLUMNS, OSMExport, export_directory, overpass_url, spreadsheet_cell, extra_tag_columns
from PIL import Image, ImageDraw, ImageFont
from qgis.core import (Qgis, QgsApplication, QgsCoordinateReferenceSystem, QgsCoordinateTransform,
                       QgsFeature, QgsGeometry, QgsMapRendererSequentialJob, QgsMapSettings,
                       QgsPalLayerSettings, QgsPointXY, QgsProject, QgsRasterLayer, QgsRectangle,
                       QgsTextBufferSettings, QgsTextFormat, QgsVectorLayer, QgsVectorLayerSimpleLabeling)
from qgis.PyQt.QtCore import QSize
from qgis.PyQt.QtGui import QColor, QFont

PRESETS = Path("/usr/share/qgis/python/plugins/quick_map_services/quickmapservices_contrib/data_sources")


def edge_positions(rows, bbox):
    """Locate a visible vertex when Overpass returned a center outside the rectangle."""
    south, west, north, east = bbox
    bounds = ",".join(map(str, bbox))
    positions = {}
    for start in range(0, len(rows), 64):
        batch = rows[start:start+64]
        selectors = []
        for kind in ("way", "relation"):
            ids = [str(int(r["osm_id"])) for r in batch if r["osm_type"] == kind]
            if ids:
                selectors.append(f"{kind}(id:{','.join(ids)});")
        if not selectors:
            continue
        query = f"[out:json][timeout:30];({''.join(selectors)});out geom({bounds});"
        with requests.post(overpass_url(), data={"data":query}, timeout=(5,35), stream=True) as resp:
            resp.raise_for_status()
            raw = bytearray()
            for chunk in resp.iter_content(65536):
                raw.extend(chunk)
                if len(raw)>16*1024*1024:
                    raise ValueError("edge geometry exceeds 16 MiB; use a smaller sheet")
        data=json.loads(raw)
        if data.get("remark"):
            raise ValueError("Overpass could not resolve edge geometry")
        for obj in data["elements"]:
            locations = list(obj.get("geometry", []))
            for member in obj.get("members", []):
                locations.extend(member.get("geometry", []))
                if "lat" in member:
                    locations.append(member)
            visible = [(v["lon"],v["lat"]) for v in locations if v and south<=v["lat"]<=north and west<=v["lon"]<=east]
            if visible:
                cx=sum(x for x,y in visible)/len(visible)
                cy=sum(y for x,y in visible)/len(visible)
                positions[obj["type"],str(obj["id"])] = min(visible,key=lambda pt:(pt[0]-cx)**2+(pt[1]-cy)**2)
    return positions


def selection_rows(bbox, filters, mode="default"):
    root=export_directory()
    query=OSMExport(bbox, columns=list(DEFAULT_COLUMNS), filters=filters if filters is not None else dict.fromkeys(DEFAULT_COLUMNS,"*"),
                    output="selection.csv", spreadsheet_safe=False, housenumber_clear=0, mode=mode)
    previous=os.environ.get("PV_DACH_OSM_EXPORT_DIR")
    with tempfile.TemporaryDirectory(dir=root,prefix=".map-selection-") as tmp:
        try:
            os.environ["PV_DACH_OSM_EXPORT_DIR"]=tmp
            result=query.run(bundle_tags=mode=="full")
        finally:
            if previous is None:
                os.environ.pop("PV_DACH_OSM_EXPORT_DIR",None)
            else:
                os.environ["PV_DACH_OSM_EXPORT_DIR"]=previous
        with Path(result["path"]).open(newline="") as f:
            rows=[r for r in csv.DictReader(f) if filters is not None or all(r[k].strip() for k in DEFAULT_COLUMNS)]
    south,west,north,east=bbox
    if mode == "full":
        for row in rows:
            row["_osm_extra_tags"] = json.loads(row["_osm_extra_tags"])
    outside=[r for r in rows if not (r["latitude"] and r["longitude"] and south<=float(r["latitude"])<=north and west<=float(r["longitude"])<=east)]
    edges=edge_positions(outside,bbox)
    for r in outside:
        xy=edges.get((r["osm_type"],r["osm_id"]))
        r["longitude"],r["latitude"]=xy if xy else (None,None)
    return rows


def road_layer(bbox, opacity):
    """Fetch road centerlines from the configured Overpass endpoint."""
    south, west, north, east = bbox
    # Include neighbouring vertices of ways crossing a sheet edge.
    margin = 0.005
    bounds = ",".join(map(str, (max(-90,south-margin), max(-180,west-margin),
                               min(90,north+margin), min(180,east+margin))))
    kinds = "motorway|trunk|primary|secondary|tertiary|unclassified|residential|living_street|service|pedestrian|road"
    query = f'[out:json][timeout:35];way["highway"~"^({kinds})(_link)?$"]["area"!="yes"]({bounds});out geom({bounds});'
    with requests.post(overpass_url(),data={"data":query},timeout=(5,40),stream=True) as response:
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_content(65536):
            body.extend(chunk)
            if len(body) > 32*1024*1024:
                raise ValueError("road geometry exceeds 32 MiB; use a smaller sheet")
    data = json.loads(body)
    if data.get("remark") or "elements" not in data:
        raise ValueError("Overpass returned incomplete road geometry")
    layer = QgsVectorLayer("MultiLineString?crs=EPSG:4326","OSM streets","memory")
    features = []
    for way in data["elements"]:
        parts = []
        line = []
        for node in way.get("geometry", []):
            if node is None:
                if len(line) >= 2:
                    parts.append(line)
                line = []
            else:
                line.append(QgsPointXY(node["lon"],node["lat"]))
        if len(line) >= 2:
            parts.append(line)
        if parts:
            feature = QgsFeature()
            feature.setGeometry(QgsGeometry.fromMultiPolylineXY(parts))
            features.append(feature)
    if not layer.dataProvider().addFeatures(features)[0]:
        raise ValueError("QGIS could not load the road geometries")
    layer.updateExtents()
    line = layer.renderer().symbol()
    line.setColor(QColor("#8de7ff"))
    line.setWidth(0.75)
    layer.setOpacity(opacity)
    return layer


def render(bbox, output, filters, dpi, basemap, long_edge_mm, road_opacity=0.25, *, rows=None, directory=None, sheet=None):
    if not 0 <= road_opacity <= 1:
        raise ValueError("road_opacity must be between 0 and 1")
    directory = directory or export_directory()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}\.png", output):
        raise ValueError("output must be a simple .png filename")
    dest = directory / output
    if dest.exists():
        raise FileExistsError("choose a new PNG filename")
    if not 96 <= dpi <= 300 or not 100 <= long_edge_mm <= 600:
        raise ValueError("dpi must be 96–300 and long_edge_mm 100–600")
    pixels = round(dpi * long_edge_mm / 25.4)
    if pixels > 5000:
        raise ValueError("maximum long edge is 5000 pixels")
    if basemap not in {"google_sat", "esri_satellite"}:
        raise ValueError("unknown QMS basemap")
    preset = configparser.ConfigParser(interpolation=None)
    with (PRESETS / basemap / "metadata.ini").open() as f:
        preset.read_file(f)
    south,west,north,east=bbox
    if rows is None:
        rows=selection_rows(bbox,filters)
    if max(abs(south), abs(north)) > 85:
        raise ValueError("outside Web Mercator coverage")
    crs = QgsCoordinateReferenceSystem("EPSG:3857")
    project = QgsProject.instance()
    transform = QgsCoordinateTransform(QgsCoordinateReferenceSystem("EPSG:4326"), crs, project)
    extent = QgsRectangle(transform.transform(QgsPointXY(west,south)), transform.transform(QgsPointXY(east,north)))
    width = max(1,round(pixels * extent.width() / max(extent.width(),extent.height())))
    height = max(1,round(pixels * extent.height() / max(extent.width(),extent.height())))
    if min(width,height) < 80:
        raise ValueError("rectangle too narrow for a labelled map")
    with tempfile.TemporaryDirectory(dir=directory,prefix=".map-") as tmp:
        points = QgsVectorLayer("Point?crs=EPSG:3857&field=label:string", "OSM", "memory")
        features = []
        if len(rows)>50000:
            raise ValueError("too many objects for one map; use a smaller sheet")
        for row in rows:
            if row["latitude"] is None or row["longitude"] is None:
                continue
            xy=float(row["longitude"]),float(row["latitude"])
            label = " ".join(v for v in [row["addr:street"],row["addr:housenumber"]] if v)
            feature = QgsFeature(points.fields())
            feature.setGeometry(QgsGeometry.fromPointXY(transform.transform(QgsPointXY(*xy))))
            feature.setAttributes([label])
            features.append(feature)
        points.dataProvider().addFeatures(features)
        points.updateExtents()
        marker = points.renderer().symbol()
        marker.setSize(1.6)
        marker.setColor(QColor("#ffbf38"))
        labels = QgsPalLayerSettings()
        labels.fieldName = "label"
        labels.placement = Qgis.LabelPlacement.OrderedPositionsAroundPoint
        labels.dist = 1.2
        style = QgsTextFormat()
        style.setFont(QFont("DejaVu Sans"))
        style.setSize(8.5)
        style.setColor(QColor("white"))
        halo = QgsTextBufferSettings()
        halo.setEnabled(True)
        halo.setSize(0.45)
        halo.setColor(QColor("#171717"))
        style.setBuffer(halo)
        labels.setFormat(style)
        points.setLabeling(QgsVectorLayerSimpleLabeling(labels))
        points.setLabelsEnabled(True)
        uri=urlencode({"type":"xyz","url":preset["tms"]["url"],"zmin":"0","zmax":preset["tms"]["zmax"]})
        raster=QgsRasterLayer(uri,preset["ui"]["alias"],"wms")
        if not raster.isValid():
            raise ValueError("QMS satellite layer is unavailable")
        settings=QgsMapSettings()
        settings.setDestinationCrs(crs)
        settings.setOutputSize(QSize(width,height))
        settings.setOutputDpi(dpi)
        engine=settings.labelingEngineSettings()
        engine.setFlag(Qgis.LabelingFlag.UsePartialCandidates,False)
        settings.setLabelingEngineSettings(engine)
        settings.setExtent(extent)
        settings.setBackgroundColor(QColor("#ff00ff"))
        roads = road_layer(bbox,road_opacity) if road_opacity else None
        settings.setLayers([points, roads, raster] if roads is not None else [points, raster])
        job=QgsMapRendererSequentialJob(settings)
        job.start()
        job.waitForFinished()
        errors=job.errors()
        if errors:
            raise ValueError("; ".join(e.message for e in errors))
        placement=job.takeLabelingResults()
        labelled=len(placement.allLabels()) if placement else 0
        stage=Path(tmp)/"map.png"
        if not job.renderedImage().save(str(stage),"PNG"):
            raise OSError("QGIS could not save PNG")
        with Image.open(stage) as rendered:
            image=rendered.convert("RGB")
        stats=image.resize((64,64),Image.Resampling.NEAREST).getdata()
        if sum(p==(255,0,255) for p in stats)>len(stats)*0.02:
            raise ValueError("incomplete satellite tiles; retry or choose another basemap")
        credit="Imagery © Google" if basemap=="google_sat" else "Imagery: Esri, Maxar, Earthstar Geographics and the GIS User Community"
        credit+="  |  © OpenStreetMap contributors"
        if sheet:
            credit=f"{sheet}    |    {credit}"
        font=ImageFont.truetype("DejaVuSans.ttf",max(10,round(6*dpi/72)))
        footer=Image.new("RGB",(width,height+font.size+12),"#202020")
        footer.paste(image,(0,0))
        ImageDraw.Draw(footer).text((6,height+3),credit,font=font,fill="white")
        footer.save(stage,dpi=(dpi,dpi))
        os.link(stage,dest)
        return dict(path=str(dest),width=footer.width,height=footer.height,dpi=dpi,
                    basemap=raster.name(),road_opacity=road_opacity,selected=len(rows),markers=len(features),labels=labelled)

def column_name(index):
    name=""
    while index:
        index,remainder=divmod(index-1,26)
        name=chr(65+remainder)+name
    return name


def write_addresses(directory, cells, map_grid, mode="default"):
    """Publish after the sheet renders succeed, using their exact row groups."""
    path = directory / f"{directory.name}.csv"
    header = list(DEFAULT_COLUMNS)
    header.insert(header.index("addr:housenumber") + 1, "housenumber_appendix")
    if map_grid:
        header.extend(["map_column", "map_row"])
    extras = []
    if mode == "full":
        keys = set()
        for objects in cells.values():
            for obj in objects:
                keys.update(obj["_osm_extra_tags"])
        extras = extra_tag_columns(keys, header)
        header.extend(name for _, name in extras)
    count = 0
    with tempfile.TemporaryDirectory(dir=directory, prefix=".addresses-") as tmp:
        staged = Path(tmp) / path.name
        with staged.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(header)
            for (iy, ix), objects in sorted(cells.items()):
                col = column_name(ix+1)
                for obj in objects:
                    raw = obj["addr:housenumber"].strip()
                    digits, suffix = re.fullmatch(r"([0-9]*)(.*)", raw, re.DOTALL).groups()
                    values = [obj["addr:street"], digits, suffix.lstrip(), obj["addr:postcode"], obj["addr:city"]]
                    if map_grid:
                        values.extend([col, iy+1])
                    if extras:
                        tags = obj["_osm_extra_tags"]
                        values.extend(tags.get(key, "") for key, _ in extras)
                    writer.writerow([spreadsheet_cell(value) for value in values])
                    count += 1
            handle.flush()
            os.fsync(handle.fileno())
        os.link(staged, path)
    return {"csv": str(path), "csv_rows": count}


def save_status(directory, **record):
    temp=directory/"status.tmp"
    temp.write_text(json.dumps(record)+"\n")
    temp.replace(directory/"status.json")


def atlas(bbox, directory, filters, dpi, basemap, long_edge_mm, sheet_width_m, sheet_height_m, plan_only, road_opacity=0.25, map_grid=1, mode="default"):
    folder=export_directory()/directory
    with (folder/".running").open("w") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        save_status(folder,status="selecting")
        try:
            rows=selection_rows(bbox,filters,mode)
            south,west,north,east=bbox
            if max(abs(south),abs(north))>85:
                raise ValueError("outside Web Mercator coverage")
            radius=6378137
            def merc(lat):
                return radius*math.asinh(math.tan(math.radians(lat)))
            def latitude(y):
                return math.degrees(math.atan(math.sinh(y/radius)))
            ymax,ymin=merc(north),merc(south)
            factor=math.cos(math.radians((north+south)/2))
            dx=math.degrees(sheet_width_m/(radius*factor))
            dy=sheet_height_m/factor
            nx=max(1,math.ceil((east-west)/dx))
            ny=max(1,math.ceil((ymax-ymin)/dy))
            cells={}
            for row in rows:
                if row["longitude"] is None or row["latitude"] is None:
                    continue
                ix=min(nx-1,max(0,int((float(row["longitude"])-west)/dx)))
                iy=min(ny-1,max(0,int((ymax-merc(float(row["latitude"])))/dy)))
                cells.setdefault((iy,ix),[]).append(row)
            total=len(cells)
            counts=dict(grid_columns=nx,grid_rows=ny,sheets=total,selected=len(rows),
                        located=sum(map(len,cells.values())),written=0,labels=0)
            with (folder/"index.csv").open("x",newline="") as f:
                index=csv.writer(f)
                index.writerow(["sheet","file","south","west","north","east","objects"])
                for (iy,ix),objects in sorted(cells.items()):
                    sheet=column_name(ix+1)+str(iy+1)
                    box=[latitude(ymax-(iy+1)*dy),west+ix*dx,
                         latitude(ymax-iy*dy),west+(ix+1)*dx]
                    index.writerow([sheet,sheet+".png",*box,len(objects)])
            if not plan_only:
                with (folder/"index.csv").open(newline="") as f:
                    for ((iy,ix),objects),entry in zip(sorted(cells.items()),csv.DictReader(f),strict=True):
                        sheet=entry["sheet"]
                        save_status(folder,status="rendering",current=sheet,**counts)
                        bounds=[float(entry[k]) for k in ("south","west","north","east")]
                        info=render(bounds,entry["file"],filters,dpi,basemap,long_edge_mm,road_opacity,rows=objects,directory=folder,sheet=sheet)
                        counts["written"]+=1
                        counts["labels"]+=info["labels"]
                counts.update(write_addresses(folder,cells,map_grid and counts["written"] > 0,mode))
            save_status(folder,status="planned" if plan_only else "done",dpi=dpi,
                        sheet_width_m=sheet_width_m,sheet_height_m=sheet_height_m,map_grid=map_grid,mode=mode,**counts)
        except Exception as exc:
            save_status(folder,status="failed",error=str(exc),**locals().get("counts",{}))
            raise


if __name__=="__main__":
    args=json.load(sys.stdin)
    app=QgsApplication([],False)
    app.setPrefixPath("/usr",True)
    app.initQgis()
    try:
        if sys.argv[1:]==["atlas"]:
            atlas(**args)
        else:
            print(json.dumps(render(**args)),flush=True)
    finally:
        app.exitQgis()
