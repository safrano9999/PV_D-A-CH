# Existing Oracle PV/QGIS deployment

Clone this repository under `/home/ubuntu/safrano9999/PV_D-A-CH` and run
`python3 deploy/oracle/setup.py` as `ubuntu`. The first run imports the existing
configuration and secret file from `/home/ubuntu/saas/deploy/oracle/pv-dach-qgis`.
Further runs preserve those files. `container.conf` supplies the existing runtime
settings; `setup.py` adds the explicit Oracle LLM environment entries.

The generated `pv-dach-qgis.container` stays in this repository and is linked
from `~/.config/containers/systemd`. Existing data and exports, the Atlas live
patches, the Overpass backend and the WebDAV data path are preserved.

Pull `ghcr.io/safrano9999/pv-d-a-ch-fedora45:latest` explicitly with `podman pull`
on Oracle before starting `pv-dach-qgis.service`. Caddy keeps its existing 6006
(WebUI/API), 6007 (MCP) and 6008 (WebDAV) frontends. Citadel owns their external
routes and Access policies. No new Fedora-AI instance is configured here.

## LLM gateway

The generated Quadlet declares `OPENAI_V1_URL=http://litellm-free-litellm:4000/v1`,
`OPENAI_V1_PROVIDER=litellm`, `OPENAI_V1_PORT=4000` and
`PV_DACH_OPENAI_V1_DEFAULT_LLM=default` as explicit `Environment=` entries.
These entries take precedence over values in its `EnvironmentFile=` files.
Its private `.env` holds a separate LiteLLM virtual key restricted to `default`;
configure the real provider/model centrally in LiteLLM.

Updating these deployment files and running `setup.py` only prepares the Quadlet.
It does not reload systemd, pull images or restart a running service. Activation
requires a separately requested reload/restart.
