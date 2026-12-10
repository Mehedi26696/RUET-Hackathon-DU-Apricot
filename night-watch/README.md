# Night Watch Service

Python 3.12 `aiohttp` implementation of the Night Watch real-time banking fraud rule engine. See the repository root [README.md](../README.md) for full architecture, failover topology, security controls, and credits.

## Run Locally

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m nightwatch
```

The API listens on `http://0.0.0.0:8000` by default and exposes `GET /health` and `POST /decide`.
Set `NIGHTWATCH_ENABLE_DOCS=1` only if you want local Swagger UI at `/docs` and `/openapi.json`.

## LLM Rule Compilation Configuration

Copy `.env.example` to `.env` and export the relevant environment variables:

- **Primary (DeepSeek):** `DEEPSEEK_API_KEY`, `DEEPSEEK_MODEL=deepseek-flash`, `DEEPSEEK_REASONING_EFFORT=none`
- **Fallback (Vertex AI Express):** `VERTEX_API_KEY`, `VERTEX_MODEL=gemini-3.5-flash-lite`, `VERTEX_FALLBACK_MODEL=gemini-4-hydrogen`, `VERTEX_THINKING_LEVEL=LOW`
- **Local deterministic fallback only:** leave provider keys unset or set `NIGHTWATCH_LLM_PROVIDER=local_only`

When multiple providers are configured, `RuleCompiler.from_env()` automatically chains DeepSeek -> Vertex primary -> Vertex fallback -> local deterministic parser (`english.py`) with quoted-literal prompt-injection masking, single-flight deduplication, and request-arrival deadline budgeting.

## Tests, Replay, and Benchmark

```bash
python -m unittest discover -s tests -v
python tools/replay.py --url http://127.0.0.1:8000
python tools/benchmark.py --url http://127.0.0.1:8000
```

## Docker

```bash
docker build -t night-watch .
docker run --rm -p 8000:8000 --env-file .env night-watch
```
