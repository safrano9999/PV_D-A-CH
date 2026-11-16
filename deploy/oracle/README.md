# Existing Oracle PV/QGIS deployment

Clone this repository under `/home/ubuntu/safrano9999/PV_D-A-CH` and run
`python3 deploy/oracle/setup.py` as `ubuntu`. The first run imports the existing
configuration and secret file from `/home/ubuntu/saas/deploy/oracle/pv-dach-qgis`.
Further runs preserve those files. `container.conf` is the Quadlet source.

The generated `pv-dach-qgis.container` stays in this repository and is linked
from `~/.config/containers/systemd`. Existing data and exports, the Atlas live
patches, the Overpass backend and the WebDAV data path are preserved.

Pull `ghcr.io/safrano9999/pv-d-a-ch-fedora45:latest` explicitly with `podman pull`
on Oracle before starting `pv-dach-qgis.service`. Caddy keeps its existing 6006
(WebUI/API), 6007 (MCP) and 6008 (WebDAV) frontends. Citadel owns their external
routes and Access policies. No new Fedora-AI instance is configured here.

## LLM gateway

The Oracle application uses `http://litellm-free-litellm:4000/v1` on
`litellm-free_default`. Set `PV_DACH_OPENAI_V1_DEFAULT_LLM=default` in
`config.conf`. Its private `.env` holds a separate LiteLLM virtual key restricted
to `default`; configure the real provider/model centrally in LiteLLM.
