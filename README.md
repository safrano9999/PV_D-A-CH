# PV_D-A-CH

Minimal runtime repo for the PV D-A-CH FastAPI/WebUI pipeline.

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
