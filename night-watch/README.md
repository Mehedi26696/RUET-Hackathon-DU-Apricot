# Night Watch

Python 3.12 HTTP service for the Night Watch event decision API.

## Run locally (Windows PowerShell)

From this directory:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m nightwatch
```

The API listens on `http://localhost:8000` by default. Open Swagger UI at
<http://localhost:8000/docs>. The raw OpenAPI document is at
<http://localhost:8000/openapi.json>, and the health check is at
<http://localhost:8000/health>.

Swagger UI loads its interface assets from unpkg, so viewing the interactive
documentation requires an internet connection. The API itself runs locally.

## Configure Gemini rule translation

If `VERTEX_API_KEY` is set, the service uses Vertex AI to translate every
ruleset by default. No `NIGHTWATCH_LLM_PRIMARY` or fallback toggle is needed.
The local parser is used when no LLM provider credentials are configured.

For local development, copy `.env.example` to `.env`, add your Vertex API key,
and export the values before starting the service. PowerShell does not load
`.env` files automatically; set the key in that terminal with:

```powershell
$env:VERTEX_API_KEY = "your-vertex-api-key"
```

The Vertex model can be selected with `VERTEX_MODEL` (defaults to
`gemini-4-hydrogen`); `VERTEX_FALLBACK_MODEL` is used if the first model fails.

## Replay the sample

Keep the service running, open a second PowerShell window in this directory,
and run:

```powershell
.\.venv\Scripts\python.exe tools\replay.py --url http://127.0.0.1:8000
```

## Run tests and benchmark

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe tools\benchmark.py --url http://127.0.0.1:8000
```

## Docker

From this directory, build and run the service:

```powershell
docker build -t night-watch .
docker run --rm -p 8000:8000 night-watch
```
