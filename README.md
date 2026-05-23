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
uvicorn webui:app --host "$HOST" --port "$PV_DACH_PORT"
```

LLM calls use an OpenAI-compatible LiteLLM proxy. Configure `LITELLM_URL`,
`LITELLM_PORT`, `LITELLM_API_KEY`, and `PV_DACH_LITELLM_MODEL`.
