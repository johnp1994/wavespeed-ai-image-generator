# WARN Act Prospect Pipeline – Cloud Run (FastAPI)

Loads the WARN Act layoff notices dataset from Hugging Face (`APProjects/us-warn-act-layoffs-notices-daily`), scores and prioritizes prospects, and exports them to Google Sheets.

## Endpoints

- `POST /run` – runs the pipeline and overwrites the Google Sheet. Add `?export=false` to skip Sheets. Returns record counts, the sheet URL and the top inferred industries.
- `GET /health` – readiness probe.

## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `HF_TOKEN` | *(optional)* | Hugging Face token |
| `HF_DATASET` | `APProjects/us-warn-act-layoffs-notices-daily` | Dataset to load |
| `SHEET_NAME` | `Prioritized_Data_Acquisition_Targets` | Sheet to open/create |
| `SPREADSHEET_ID` | *(recommended)* | Existing sheet ID (overrides name) |
| `SHARE_WITH_EMAIL` | *(optional)* | Share a newly created sheet with this email |

## Google Sheets auth

Colab login is replaced by Application Default Credentials. On Cloud Run, the service account is used:

1. Enable the **Google Sheets API** and **Google Drive API** in your project.
2. Create a Sheet and share it (Editor) with the Cloud Run service account email, then set `SPREADSHEET_ID`.

Locally: `gcloud auth application-default login --scopes=https://www.googleapis.com/auth/spreadsheets,https://www.googleapis.com/auth/drive,https://www.googleapis.com/auth/cloud-platform`

## Local development

```powershell
pip install -r requirements.txt
$env:HF_TOKEN = "..."
uvicorn main:app --reload --port 8000
Invoke-RestMethod -Method POST -Uri "http://localhost:8000/run?export=false"
```

## Docker

```powershell
docker build -t warn-act .
docker run -p 8080:8080 -e HF_TOKEN=... warn-act
```

## Deploy to Cloud Run

```bash
gcloud run deploy warn-act \
  --source . \
  --region us-central1 \
  --memory 2Gi \
  --timeout 900 \
  --set-env-vars SPREADSHEET_ID=YOUR_SHEET_ID \
  --set-secrets HF_TOKEN=hf-token:latest \
  --no-allow-unauthenticated
```

Trigger on a schedule with Cloud Scheduler (OIDC auth) calling `POST /run`.

## Calling from n8n

Add an **HTTP Request** node:

- **Method:** POST
- **URL:** `https://<your-cloud-run-url>/run`
- **Header:** `X-API-Key: <your API_KEY>` (only if you set `API_KEY`)
- **Body (JSON, all fields optional):**
```json
{ "only_ideal": true, "states": ["CA", "TX"], "max_priority_tier": 2, "limit": 100, "export_to_sheets": false }
```
- **Timeout:** raise to ~600000 ms under Options.

The response contains `total_records`, `ideal_prospects`, `returned`, `top_industries`, `sheet_url` and a `records` array. Add a **Split Out** node on `records` to get one n8n item per company.

If the service is deployed with `--no-allow-unauthenticated`, use `--allow-unauthenticated` plus `API_KEY` instead (or configure Google OIDC credentials in n8n).
