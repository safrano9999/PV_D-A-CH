# PV_D-A-CH

Minimal runtime repo for the PV D-A-CH FastAPI/WebUI pipeline.

## Fedora 45 / Oracle ARM64 variant

`Containerfile.fedora45` uses Fedora 45 stable packages, QGIS 4.2.3 and the
QGIS MCP 0.15.2 source pinned to its release commit. QGIS itself is not compiled.
The original Ubuntu `Containerfile` remains separate. Build and image tests run
only on GitHub-hosted runners through the workflow maintained in
`SCRIPTS/githubactions/PV_D-A-CH`; no local image builds are needed.

Run `./setup.sh` without options in the deployment directory. It invokes the
unchanged central `config.sh`, which selects the `fedora45-ai-pv-dach.*_example`
triple, and produces `pv-dach-qgis.container` plus `pv-dach-qgis-baremetal.service`.
Existing configuration is reused by the configurator. Setup prints the `ln -s`
commands; it does not link units, pull images or start services automatically.
The Quadlet runs the complete QGIS/MCP/API image. The alternative native service
runs the WebUI/API with an already installed `.venv`, `venv`, or system Python;
QGIS Desktop/MCP must be provisioned separately for that mode. Do not start both
alternatives together. Inspect the generated Quadlet and preserve its image command.
Oracle uses ordinary explicit Podman pulls; core/Rafael image adoption uses Smart1.

The Fedora image runs as UID 1000. Use `UserNS=keep-id:uid=1000,gid=1000` with
rootless Podman so an ubuntu-owned bind directory stays writable. Persist `/data`
and optionally mount a separate host directory at `/data/exports`. No host ports
are published by default. Attach to the same network as Caddy and Overpass.

Fixed internal endpoints:

* HTTP API and WebUI: `http://pv-dach-qgis:9000`
* Streamable HTTP MCP: `http://pv-dach-qgis:8000/mcp`
* QGIS plugin socket: `127.0.0.1:9876`, private to this container

Set different random values of at least 32 characters for `PV_DACH_API_TOKEN`
and `PV_DACH_MCP_TOKEN`. The API accepts Bearer authentication; the WebUI also
accepts HTTP Basic (any username, API token as password). MCP requires its own
Bearer token. QGIS MCP includes powerful code-execution and file tools and must
remain behind this authentication and a trusted proxy. Only the Overpass data
service is intended to be public without authentication. Internal ports cannot
be changed through the examples; only host mappings/reverse-proxy ports vary.

The Fedora supervisor starts a real QGIS Desktop session under Xvfb, the MCP server
and one API worker. A required process exiting stops the container so systemd can
restart it. Application TOML, SQLite and the QGIS profile live in `/data`; image
updates do not reset operator configuration. The image contains no Podman socket.

## OSM CSV export bridge

Set `PV_DACH_OVERPASS_URL=http://geo-pilot-overpass:80/api/interpreter` and
`PV_DACH_OSM_EXPORT_DIR=/data/exports`. Loopback would address the QGIS container,
not the separate Overpass container. Operator-configured internal endpoints are
supported; callers cannot supply an arbitrary target URL.

MCP tools `osm_export_csv` and `osm_export_status` use the same background worker
as the HTTP API. Calling `osm_export_csv` with just `bbox` and `output` writes
five columns in order: `addr:street`, `addr:housenumber`, `housenumber_appendix`,
`addr:postcode`, `addr:city`. The four source tags are required.
For every export that includes `addr:housenumber`, `housenumber_clear=1` (default)
keeps the leading digits and writes the remaining text to the appendix column.
For example, `11a` yields `11` and `a`, and `2/4` yields `2` and `/4`.
Plain numbers have an empty appendix. Values without leading digits go entirely
in the appendix. Use `housenumber_clear=0` (CLI: `--housenumber-clear 0`)
to keep the original value in a single column.
Custom literal columns can use this projection with `complete_columns=true`.
Use `POST /api/osm/exports` and `GET /api/osm/exports/{job_id}` for HTTP. Starting a job returns
immediately; poll until `done` or `failed`. The CSV stays on disk and only its path,
columns and row count pass through MCP. One export runs at a time, without QGIS or
the application database. Example request:

```json
{"bbox":[48.13,11.56,48.15,11.59],"filters":{"addr:housenumber":"*"},"columns":["addr:*","name"],"output":"munich.csv"}
```

For satellite PNGs, `osm_export_png` renders a single rectangle and
`osm_export_atlas` renders occupied sheets under `atlas_<name>/` in the
export directory. The Fedora image includes QuickMapServices 1.5.3 with
Google Satellite and Esri Satellite presets. `road_opacity` defaults to
0.25 and accepts values from 0 to 1. The default atlas uses 1,000 × 1,000 m
sheets at 300 DPI with a 420 mm long edge. Column letters run east from A,
row numbers run south from 1. Poll `osm_atlas_status` for sheet, object
and label counts. Crowded sheets can have more markers than visible labels.

After the maps are complete, `atlas_<name>/atlas_<name>.csv` contains the plotted rows.
`map_grid=1` adds `map_column` and `map_row`; `map_grid=0` omits both.
For both CSV and atlas exports, `mode="default"` keeps the usual projection.
Set `mode="full"` to append every additional OSM tag found on the selected objects,
sorted by tag name. Missing values are blank. The address fields and optional atlas
sheet references stay at the left. Standalone exports omit sheet references.
`plan_only=true` writes the sheet index without fetching imagery.

The bbox order is south, west, north, east. Filters are ANDed; `*` means a tag must
exist, other values are exact matches. Nodes, ways and relations are included and
deduplicated by OSM type/ID. Ways/relations use Overpass bounding-box centers, which
are representative coordinates, not precise address points or guaranteed points
inside the requested rectangle. Missing tags are blank. Only data actually present
on the configured server can be exported. City/PLZ geocoding is not part of this
rectangle tool.

Exports use bounded downloads (256 MiB), disk staging (up to one million rows),
at most 512 matching tag columns and atomic no-overwrite publication. Overpass
error remarks fail the job even after HTTP 200. Existing filenames/symlinks are
rejected. Formula-like CSV cells are prefixed with an apostrophe by default; raw
values are available through the API's explicit `spreadsheet_safe=false` option.
Job status survives restart; interrupted jobs are reported as failed. Operators
own export retention and disk capacity; successful exports are never auto-deleted.

Direct invocation inside the container:

```sh
/opt/pv-dach-venv/bin/python functions/osm_export.py \
  --bbox 48.13 11.56 48.15 11.59 --columns 'addr:*' --output munich.csv
```

The existing PLZ import (`/api/osm/run`) remains separate and writes to the PV
database. The CSV exporter does not require country/postcode area polygons.

## Local Setup

Copy the examples and fill the runtime values:

```sh
cp env.example .env
cp config.conf_example config.conf
./config.sh
```

Install runtime dependencies:

```sh
python3 -m pip install -r requirements.txt
```

Run the WebUI:

```sh
uvicorn webui:app --host "$FASTAPI_HOST" --port "$PV_DACH_PORT"
```

LLM calls use one or more OpenAI-compatible v1 endpoints. Configure `OPENAI_V1_PROVIDER`,
`OPENAI_V1_URL`, `OPENAI_V1_PORT`, `OPENAI_V1_KEY`, and `PV_DACH_OPENAI_V1_DEFAULT_LLM`.

## Optional QGIS Webhook

The PV D-A-CH image includes the lightweight `adnanh/webhook` binary. The
`fedora43-ai` image carries the binary too, but leaves the service disabled. In
the PV D-A-CH image it starts only when the container receives:

```ini
PV_DACH_QGIS_WEBHOOK_SERVER_ON=true
PV_DACH_QGIS_WEBHOOK_SERVER_PORT=9000
PV_DACH_QGIS_WEBHOOK_SERVER_TOKEN=<secret>
```

The external host port is configured separately with
`PV_DACH_QGIS_WEBHOOK_SERVER_PUBLISH_PORT`. Containers on the same network use the
internal port directly and do not need it published.

If `TS_AUTHKEY` is set, the Ubuntu/QGIS container starts Tailscale during
container init using the same generic key name as the container stacks. It runs
inside the container with userspace networking and exposes the QGIS webhook with
`tailscale serve` when the webhook server is enabled.

PV D-A-CH instances without a local QGIS runtime use the service with:

```ini
PV_DACH_QGIS_WEBHOOK_CLIENT_URL=http://qgis:9000
PV_DACH_QGIS_WEBHOOK_CLIENT_TOKEN=<same-secret>
```

When `PV_DACH_QGIS_WEBHOOK_CLIENT_URL` is empty, the existing local QGIS execution path is
used unchanged. The webhook accepts structured render parameters and invokes a
fixed PyQGIS runner; it does not accept shell commands from the request.

On a baremetal QGIS installation, install or refresh the equivalent systemd
user service with:

```sh
./set_qgis_webhook_daemon.sh
```

The launcher uses the same `python_header.py` configuration priority as the
rest of PV D-A-CH. The service is installed but remains stopped while
`PV_DACH_QGIS_WEBHOOK_SERVER_ON=false`.
