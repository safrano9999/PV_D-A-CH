---
name: map-sources-finder
description: "Find the best and most current satellite/aerial imagery source (WMS/WMTS/XYZ) for a given PLZ in D-A-CH. Updates map_sources.toml with the optimal source URL. Use when: adding a new PLZ region, checking if better imagery exists, or setting up map sources before running PV_D-A-CH.py vision analysis."
---

# Map Sources Finder

Find and configure the best aerial/satellite imagery for a PLZ in Germany, Austria, or Switzerland.

## File Location

The config file to update: `map_sources.toml` in the PV_D-A-CH.py project directory.

## Workflow

1. **Determine the country and region** from the PLZ:
   - DE: Identify the Bundesland (each has its own Landesvermessungsamt)
   - AT: basemap.at covers everything
   - CH: swisstopo covers everything

2. **Search for the official WMS/WMTS endpoint**:
   - Use web_search: `"<Bundesland> WMS Orthofoto DOP Open Data"`
   - Look for `owsproxy`, `geoportal`, or official Landesamt domains
   - Verify the URL responds (GetCapabilities request)

3. **Evaluate the source**:
   - **Aktualität (wichtiges Kriterium)**: Neueres Kartenmaterial bevorzugen. Befliegungsjahr prüfen (steht oft in GetCapabilities oder auf der Webseite des Landesamts). <1 Jahr ideal, <2 Jahre akzeptabel, >3 Jahre nur als Fallback.
   - Resolution: ≤20cm preferred, ≤50cm minimum
   - License: Must be Open Data / freely usable
   - Availability: WMS must respond reliably

4. **Update map_sources.toml**:
   ```toml
   [plz.XXXXX]
   url = "<WMS/WMTS/XYZ URL>"
   type = "wms|wmts|xyz"
   layer = "<layer name if WMS>"
   name = "<human readable name>"
   resolution = "<resolution>"
   year = "<Befliegungsjahr, z.B. 2025>"
   notes = "<license, update cycle, etc.>"
   ```

5. **Test the source**: Verify with a GetMap request or tile download that imagery is returned.

## Known Sources (D-A-CH)

### Austria (all PLZs)
- **basemap.at**: `https://maps.wien.gv.at/basemap/bmaporthofoto30cm/normal/google3857/{z}/{y}/{x}.jpeg`
- Type: xyz, 30cm, Open Data

### Switzerland (all PLZs)  
- **swisstopo**: `https://wmts.geo.admin.ch/1.0.0/ch.swisstopo.swissimage-product/default/current/3857/{z}/{x}/{y}.jpeg`
- Type: xyz, 10cm, Open Data

### Germany (per Bundesland)
Search pattern: `<Landesamt> WMS Orthofoto DOP Open Data`

| Bundesland | Amt | Typical URL pattern |
|---|---|---|
| BW | LGL | `owsproxy.lgl-bw.de` |
| BY | LDBV | `geoservices.bayern.de` |
| NRW | Geobasis NRW | `www.wms.nrw.de` |
| Berlin | FIS-Broker | `fbinter.stadt-berlin.de` |
| Other | Search! | Varies |

## Priority Order

When multiple sources exist for a PLZ, **Aktualität schlägt Auflösung**:
1. **Landesamt WMS** (aktuellste Bilder, höchste Auflösung) → Befliegungsjahr prüfen!
2. **National service** (basemap.at, swisstopo) → Meist jährlich aktualisiert
3. **ESRI World Imagery** (Fallback, oft 1-3 Jahre alt)

## Validation

After adding a source, verify:
```bash
# For WMS:
curl -s "<URL>SERVICE=WMS&REQUEST=GetCapabilities" | head -5

# For XYZ (test one tile):
curl -s -o /dev/null -w "%{http_code}" "<URL with z=15,x=17000,y=11000>"
```
