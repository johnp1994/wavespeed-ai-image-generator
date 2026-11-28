# WaveSpeed AI Image Generator

[![CI](https://github.com/johnp1994/wavespeed-ai-image-generator/actions/workflows/ci.yml/badge.svg)](https://github.com/johnp1994/wavespeed-ai-image-generator/actions/workflows/ci.yml)
[![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

Turns a list of text prompts into finished image URLs in one HTTP call.
It is the polling step an n8n or Cloud Run workflow should not have to build, including batch catalog imagery for logistics.

A FastAPI service submits every prompt to [WaveSpeed](https://wavespeed.ai/docs/get-started-api), polls each prediction to a terminal status, and answers only when the whole batch is done. `results[i]` matches `prompts[i]`. One failed prompt does not drop the rest.

## Architecture

```mermaid
sequenceDiagram
    participant N as n8n
    participant S as Cloud Run FastAPI
    participant W as WaveSpeed

    N->>S: POST /generate
    par up to MAX_CONCURRENCY jobs
        S->>W: POST /api/v3/{model}
        W-->>S: prediction id
        loop poll, interval grows from 2s toward 10s
            S->>W: GET /predictions/{id}/result
            W-->>S: status
        end
    end
    S-->>N: results with image URLs
```

The caller waits on one request. Submit, backoff, and the poll live in this service.

## Screenshots

No sample images are checked in. A placeholder URL is not a demo. Before pinning this repo, add two to four real generations under `docs/screenshots/` and paste the markdown under this note. The fence is a template, so GitHub does not render a broken image today.

```
![Pack shot from a SKU prompt](docs/screenshots/pack-shot.png)
![Carton on a dock](docs/screenshots/dock-carton.png)
```

## Logistics use case

A catalog or customer-ops flow already living in n8n can turn a list of SKUs into pack shots without a separate image pipeline. Each item carries a product name, pack size, and a short scene note. Those become prompts. This service takes the batch (up to `MAX_PROMPTS`), waits out WaveSpeed, and returns every URL so the next node can attach the image to the catalog row, a customer update, or a dock-side exception email. Image generation stays off the system of record.

There is no measured saving checked in here. Replace this sentence with a real one after a catalog run (how many SKUs, how long the batch took).

## Quickstart

You need Python 3.12 and a [WaveSpeed API key](https://wavespeed.ai/docs/get-started-api). `/health` does not need a key. `/generate` does.

The key is read from the `X-WaveSpeed-Api-Key` header when that header is non-empty. Otherwise the service uses `WAVESPEED_API_KEY`. The sample values `your_wavespeed_api_key_here`, `YOUR_KEY`, and `YOUR_KEY_HERE` count as unset.

### Local

From the repo root:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Edit `.env` and replace `your_wavespeed_api_key_here` with a real key. The process loads `.env` on startup and will not override a variable that is already set.

```bash
uvicorn main:app --port 8000
```

In another shell, still from the repo root:

```bash
curl -s http://127.0.0.1:8000/health

curl -s -X POST http://127.0.0.1:8000/generate \
  -H "Content-Type: application/json" \
  -d '{"prompts":["a sunset over mountains"]}'
```

That second call uses the key from `.env`. To pass the key yourself instead, leave `WAVESPEED_API_KEY` unset and send the header:

```bash
curl -s -X POST http://127.0.0.1:8000/generate \
  -H "Content-Type: application/json" \
  -H "X-WaveSpeed-Api-Key: $WAVESPEED_API_KEY" \
  -d '{"prompts":["studio photo of a sealed carton on a pallet, soft daylight"]}'
```

Interactive docs: <http://127.0.0.1:8000/docs>.

PowerShell, from the repo root:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
# Edit .env and replace your_wavespeed_api_key_here with a real key.
uvicorn main:app --port 8000
```

```powershell
Invoke-RestMethod http://127.0.0.1:8000/health

Invoke-RestMethod -Method POST -Uri http://127.0.0.1:8000/generate `
  -ContentType "application/json" `
  -Body '{"prompts":["a sunset over mountains"]}'
```

### Docker

```bash
docker build -t wavespeed-ai .
docker run --rm -p 8080:8080 -e PORT=8080 -e WAVESPEED_API_KEY=YOUR_REAL_KEY wavespeed-ai
```

Then `curl -s http://127.0.0.1:8080/health`. The same `/generate` body works on port 8080. `YOUR_REAL_KEY` above is a stand-in: the literals `YOUR_KEY` and `YOUR_KEY_HERE` are ignored on purpose.

### Cloud Run

Set the Cloud Run request timeout above the worst case, about `POLL_TIMEOUT_SECONDS * ceil(prompts / MAX_CONCURRENCY)`. The defaults are 300 seconds, 10 prompts, and 5 at a time, so two waves can take about 10 minutes. `--timeout 900` leaves room.

**Key on the service (n8n does not send a WaveSpeed header).** Put the key in Secret Manager and require a caller identity. Do not combine this with `--allow-unauthenticated`. Anyone who could hit a public URL would spend the key.

```bash
echo -n "YOUR_REAL_KEY" | gcloud secrets create wavespeed-api-key --data-file=-

gcloud run deploy wavespeed-ai \
  --source . \
  --region us-central1 \
  --no-allow-unauthenticated \
  --set-secrets WAVESPEED_API_KEY=wavespeed-api-key:latest \
  --timeout 900
```

How a private caller gets an identity token: [Cloud Run service-to-service authentication](https://cloud.google.com/run/docs/authenticating/service-to-service).

**Key on the caller.** Leave `WAVESPEED_API_KEY` unset and send `X-WaveSpeed-Api-Key` from n8n. The service holds no WaveSpeed credential. This is the setup that can be public.

```bash
gcloud run deploy wavespeed-ai \
  --source . \
  --region us-central1 \
  --allow-unauthenticated \
  --timeout 900
```

Build in Artifact Registry first if you prefer that over `--source`:

```bash
gcloud builds submit --tag gcr.io/YOUR_PROJECT_ID/wavespeed-ai

gcloud run deploy wavespeed-ai \
  --image gcr.io/YOUR_PROJECT_ID/wavespeed-ai \
  --region us-central1 \
  --no-allow-unauthenticated \
  --set-secrets WAVESPEED_API_KEY=wavespeed-api-key:latest \
  --timeout 900
```

## API

### `GET /health`

```json
{"status": "ok"}
```

Does not call WaveSpeed. Use it as the Cloud Run probe.

### `POST /generate`

Header `X-WaveSpeed-Api-Key` is optional when `WAVESPEED_API_KEY` is set, and required when it is not. A non-empty header wins over the environment variable.

```json
{
  "prompts": ["a sunset over mountains", "studio photo of a sealed carton on a pallet"],
  "seed": -1,
  "size": "1024*1024"
}
```

The shape of a finished batch (these are not live URLs):

```json
{
  "results": [
    {
      "prompt": "a sunset over mountains",
      "status": "completed",
      "urls": ["https://example.com/outputs/sunset.png"],
      "error": null
    },
    {
      "prompt": "studio photo of a sealed carton on a pallet",
      "status": "failed",
      "urls": [],
      "error": "content policy"
    }
  ]
}
```

| Status | Meaning |
|---|---|
| `completed` | `urls` lists the WaveSpeed outputs for that prompt. |
| `failed` | That prompt failed. `error` says why. Other prompts are unaffected. |
| `timeout` | This service stopped polling. WaveSpeed may still finish the job and bill it. |

Validation errors (empty batch, too many prompts, blank prompt) are HTTP 422. A missing key is HTTP 401. An invalid `WAVESPEED_MODEL` is HTTP 500, and nothing is sent to WaveSpeed.

`seed` `-1` asks WaveSpeed for a random seed. `size` is `width*height`, for example `1024*1024`. What a model accepts is documented on that model's page.

## n8n

Use one HTTP Request node. You do not need another node to poll WaveSpeed.

- Method: `POST`
- URL: `https://<your-cloud-run-url>/generate`
- Body: JSON

```json
{
  "prompts": ["{{ $json.output }}"]
}
```

`output` is whatever field the previous node used for the prompt. Change the expression to match your item. For a catalog batch, either run the node once per SKU or collect up to `MAX_PROMPTS` strings in `prompts`.

If the Cloud Run service does not have `WAVESPEED_API_KEY` set, add a header. Store the key as an n8n credential, not in the workflow export.

| Header | Value |
|---|---|
| `X-WaveSpeed-Api-Key` | WaveSpeed API key |

If the service does have the key, omit that header. The node output is the `results` array.

## Configuration

Read once at startup, except `WAVESPEED_API_KEY` and `WAVESPEED_MODEL`, which are read on each request. Restart after editing the others. Copy [`.env.example`](.env.example) to `.env` for local use.

| Variable | Default | Description |
|---|---|---|
| `WAVESPEED_API_KEY` | unset | Fallback key when the request has no `X-WaveSpeed-Api-Key` header. |
| `WAVESPEED_MODEL` | `google/nano-banana-pro/text-to-image` | Model id, appended to `https://api.wavespeed.ai/api/v3/`. Not a URL. |
| `POLL_INTERVAL_SECONDS` | `2` | First gap between result polls. WaveSpeed asks for at least 2 seconds. |
| `POLL_BACKOFF_FACTOR` | `1.5` | Multiplier applied after each non-terminal poll. |
| `POLL_INTERVAL_MAX_SECONDS` | `10` | Ceiling for the poll gap. |
| `POLL_TIMEOUT_SECONDS` | `300` | Give up on a job after this many seconds. The item's status is `timeout`. |
| `HTTP_TIMEOUT_SECONDS` | `30` | Timeout of one HTTP call to WaveSpeed. Independent of the poll deadline. |
| `MAX_PROMPTS` | `10` | Maximum prompts in one request. |
| `MAX_CONCURRENCY` | `5` | How many submit-and-poll tasks run at once. |
| `MAX_RETRIES` | `2` | Extra attempts after a failed poll GET (3 tries total). |
| `RETRY_BACKOFF_SECONDS` | `1` | Starting delay for those retries. Doubles each time, capped at 30 seconds. A numeric `Retry-After` is honored up to 60 seconds. |

Each prompt is also limited to 4000 characters. That cap is `MAX_PROMPT_CHARS` in `main.py`.

Poll retries apply to `408`, `429`, `500`, `502`, `503`, `504`, and to dropped GET connections. Submit `POST`s are not retried on those statuses. WaveSpeed may have accepted and billed the task even when the HTTP response never came back ([API integration](https://wavespeed.ai/docs/docs-api)). A submit is retried only when the TCP connection never opened (`ConnectError` / `ConnectTimeout`).

## Limitations and security

- This service has no user login. Lock the key to the deployment that holds it: Secret Manager plus `--no-allow-unauthenticated`. A public service should not have `WAVESPEED_API_KEY` set. Callers then send `X-WaveSpeed-Api-Key`, and they spend their own key.
- The model is chosen by the operator (`WAVESPEED_MODEL`), not by the caller, so a public caller cannot switch the deployment onto a more expensive model. Values that look like a URL or a path (`..`) are rejected.
- A client-side poll timeout is not a WaveSpeed failure. The prediction can still complete and be billed. Submit calls are not automatically retried, for the same billing reason.
- There is no cost meter. Price depends on the model; see WaveSpeed's pricing for `WAVESPEED_MODEL`. Logs include a truncated prompt, a prediction id, status, and elapsed seconds. They never include the API key.
- Images are not stored. The response contains the URLs WaveSpeed returned.
- `.env` is gitignored. The loader only applies the variables in the table above, and it will not overwrite the process environment.

## Development

```bash
pip install -r requirements.txt -r requirements-dev.txt
ruff check .
ruff format --check .
python -m pytest
```

Tests mock WaveSpeed with [respx](https://github.com/lundberg/respx). No API key is required. CI runs ruff, pytest, and a Docker build that must answer `/health`.

## Built with

- [Python 3.12](https://www.python.org/)
- [FastAPI](https://fastapi.tiangolo.com/) and [Pydantic](https://docs.pydantic.dev/)
- [httpx](https://www.python-httpx.org/)
- [Docker](https://docs.docker.com/)
- [Google Cloud Run](https://cloud.google.com/run)
- [n8n](https://n8n.io/)
- [WaveSpeed AI](https://wavespeed.ai/docs/get-started-api)

## License

[MIT](LICENSE) © [John Panagiotopoulos](https://github.com/johnp1994)
