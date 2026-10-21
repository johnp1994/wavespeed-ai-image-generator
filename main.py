import json
import logging
import os
from typing import Any, Optional

import google.auth
import gspread
import pandas as pd
from datasets import load_dataset
from fastapi import Depends, FastAPI, Header, HTTPException
from gspread_dataframe import set_with_dataframe
from pydantic import BaseModel, Field

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
HF_DATASET = os.environ.get("HF_DATASET", "APProjects/us-warn-act-layoffs-notices-daily")
HF_TOKEN = os.environ.get("HF_TOKEN") or os.environ.get("HUGGINGFACE_API_KEY")
SHEET_NAME = os.environ.get("SHEET_NAME", "Prioritized_Data_Acquisition_Targets")
# Optional: open an existing sheet by ID (recommended on Cloud Run) instead of by name
SPREADSHEET_ID = os.environ.get("SPREADSHEET_ID")
# Optional: email to share a newly created sheet with (service account owns it otherwise)
SHARE_WITH_EMAIL = os.environ.get("SHARE_WITH_EMAIL")

# Optional shared secret; n8n sends it as the X-API-Key header
API_KEY = os.environ.get("API_KEY")

SHEETS_SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

LOGISTICS_KEYWORDS = r"logistics|supply\s?chain|freight|broker|shipping|transport"

OUTPUT_COLUMNS = [
    "priority_tier", "ideal_data_prospect", "closing_within_180d", "is_smb", "estimated_size",
    "company", "state", "location", "notice_type", "is_closure",
    "effective_date", "days_to_effective", "employees_affected", "is_logistics", "first_seen",
]

# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------
app = FastAPI(
    title="WARN Act Prospect Pipeline",
    description="Loads WARN Act layoff notices from Hugging Face, prioritizes prospects, "
                "and exports them to Google Sheets.",
    version="1.0.0",
)


class RunRequest(BaseModel):
    export_to_sheets: bool = False
    only_ideal: bool = False
    states: Optional[list[str]] = None
    max_priority_tier: Optional[int] = Field(None, ge=1, le=5, description="Keep tiers <= this number")
    limit: Optional[int] = Field(None, ge=1)


class RunResponse(BaseModel):
    total_records: int
    ideal_prospects: int
    returned: int
    sheet_url: Optional[str] = None
    top_industries: dict[str, int]
    records: list[dict[str, Any]]


def verify_api_key(x_api_key: Optional[str] = Header(None)):
    """If API_KEY env var is set, require a matching X-API-Key header."""
    if API_KEY and x_api_key != API_KEY:
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key.")


# ---------------------------------------------------------------------------
# Core helpers
# ---------------------------------------------------------------------------
def load_data() -> pd.DataFrame:
    logger.info("Loading dataset %s from Hugging Face...", HF_DATASET)
    dataset = load_dataset(HF_DATASET, token=HF_TOKEN)
    # Combine all available splits into one DataFrame
    return pd.concat([pd.DataFrame(dataset[split]) for split in dataset.keys()], ignore_index=True)


def assign_priority(row) -> str:
    days = row["days_to_effective"]
    is_upcoming = pd.notna(days) and days > 0

    if row["is_logistics"] and row["is_closure"] and is_upcoming:
        return "1 - Ideal (Logistics & Upcoming Closure)"
    elif row["is_closure"] and is_upcoming:
        return "2 - High (Any Industry Upcoming Closure)"
    elif row["is_logistics"] and is_upcoming:
        return "3 - Medium (Logistics Upcoming Layoff)"
    elif is_upcoming:
        return "4 - Low (Any Industry Upcoming Layoff)"
    return "5 - Past Event / Unknown Date"


def estimate_size(count) -> str:
    if count > 10:
        return "Large Enterprise (10+ notices)"
    elif count >= 3:
        return "Mid-Size / Regional (3-10 notices)"
    return "Small / Local (1-2 notices)"


def infer_industry(company_name) -> str:
    """No native industry column in WARN data, so infer from company-name keywords."""
    name = str(company_name).lower()
    if any(w in name for w in ["logistics", "freight", "transport", "shipping", "supply", "trucking"]):
        return "Logistics & Transport"
    elif any(w in name for w in ["hospital", "health", "medical", "care", "clinic", "pharma"]):
        return "Healthcare & Medical"
    elif any(w in name for w in ["tech", "software", "network", "system", "data", "it ", "digital"]):
        return "Technology"
    elif any(w in name for w in ["retail", "store", "market", "shop", "apparel", "mart"]):
        return "Retail"
    elif any(w in name for w in ["food", "restaurant", "farm", "bakery", "beverage", "kitchen", "dining"]):
        return "Food & Beverage"
    elif any(w in name for w in ["mfg", "manufacturing", "industrial", "steel", "factory", "plastics"]):
        return "Manufacturing"
    elif any(w in name for w in ["bank", "financial", "capital", "credit", "insurance", "wealth"]):
        return "Finance & Insurance"
    return "Other / Unclassified"


def process_data(df: pd.DataFrame) -> pd.DataFrame:
    logger.info("Processing and filtering data...")
    df = df.copy()
    df["notice_date"] = pd.to_datetime(df["notice_date"], errors="coerce")
    df["effective_date"] = pd.to_datetime(df["effective_date"], errors="coerce")
    now = pd.Timestamp.now()

    df["days_to_effective"] = (df["effective_date"] - now).dt.days

    # Identify closure events and logistics companies
    df["is_closure"] = df["notice_type"].str.contains("clos|shut|liquid", case=False, na=False)
    df["is_logistics"] = (
        df["company"].str.contains(LOGISTICS_KEYWORDS, case=False, na=False)
        | df["company_canonical"].str.contains(LOGISTICS_KEYWORDS, case=False, na=False)
    )

    prospects = df.copy()
    prospects["priority_tier"] = prospects.apply(assign_priority, axis=1)
    prospects = prospects.sort_values(["priority_tier", "days_to_effective"], ascending=[True, True])

    # Estimate company size based on historical notice frequency
    company_notice_counts = df["company_canonical"].value_counts()
    prospects["total_historical_notices"] = prospects["company_canonical"].map(company_notice_counts)
    prospects["estimated_size"] = prospects["total_historical_notices"].apply(estimate_size)

    # Data broker specific flags
    prospects["closing_within_180d"] = (
        (prospects["days_to_effective"] > 0) & (prospects["days_to_effective"] <= 180)
    )
    prospects["is_smb"] = prospects["estimated_size"].isin(
        ["Small / Local (1-2 notices)", "Mid-Size / Regional (3-10 notices)"]
    )
    prospects["ideal_data_prospect"] = (
        prospects["closing_within_180d"] & prospects["is_smb"] & prospects["is_closure"]
    )

    result = prospects[OUTPUT_COLUMNS]
    logger.info("Data processed! %d records.", len(result))
    return result


def export_to_sheets(df: pd.DataFrame) -> str:
    """Write the DataFrame to Google Sheets using the Cloud Run service account (ADC)."""
    creds, _ = google.auth.default(scopes=SHEETS_SCOPES)
    gc = gspread.authorize(creds)

    df_for_sheets = df.copy().fillna("")  # Sheets API doesn't like NaNs
    df_for_sheets["effective_date"] = df_for_sheets["effective_date"].astype(str)

    if SPREADSHEET_ID:
        sh = gc.open_by_key(SPREADSHEET_ID)
        worksheet = sh.sheet1
        worksheet.clear()
    else:
        try:
            sh = gc.open(SHEET_NAME)
            worksheet = sh.sheet1
            worksheet.clear()
            logger.info("Found existing sheet '%s'. Overwriting.", SHEET_NAME)
        except gspread.exceptions.SpreadsheetNotFound:
            sh = gc.create(SHEET_NAME)
            worksheet = sh.sheet1
            if SHARE_WITH_EMAIL:
                sh.share(SHARE_WITH_EMAIL, perm_type="user", role="writer")
            logger.info("Created new sheet '%s'.", SHEET_NAME)

    set_with_dataframe(worksheet, df_for_sheets)
    return sh.url


def industry_counts(df: pd.DataFrame) -> pd.Series:
    ideal = df[df["ideal_data_prospect"]].copy()
    ideal["inferred_industry"] = ideal["company"].apply(infer_industry)
    return ideal["inferred_industry"].value_counts()


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
@app.get("/health")
def health():
    """Cloud Run readiness / liveness probe."""
    return {"status": "ok"}


@app.post("/run", response_model=RunResponse, dependencies=[Depends(verify_api_key)])
def run_pipeline(req: RunRequest = RunRequest()):
    """
    n8n-friendly endpoint. Loads the WARN dataset, prioritizes prospects and
    returns them as JSON (`records`). Optionally exports to Google Sheets.
    All body fields are optional; an empty body `{}` works.
    """
    try:
        final = process_data(load_data())
        sheet_url = export_to_sheets(final) if req.export_to_sheets else None
    except Exception as exc:
        logger.exception("Pipeline failed")
        raise HTTPException(status_code=500, detail=str(exc))

    counts = industry_counts(final)
    total = len(final)
    ideal_total = int(final["ideal_data_prospect"].sum())

    out = final
    if req.only_ideal:
        out = out[out["ideal_data_prospect"]]
    if req.states:
        out = out[out["state"].isin([s.upper() for s in req.states])]
    if req.max_priority_tier:
        out = out[out["priority_tier"].str[0].astype(int) <= req.max_priority_tier]
    if req.limit:
        out = out.head(req.limit)

    out = out.copy()
    out["effective_date"] = out["effective_date"].astype(str).replace("NaT", "")
    records = json.loads(out.to_json(orient="records", date_format="iso"))  # NaN -> null

    return RunResponse(
        total_records=total,
        ideal_prospects=ideal_total,
        returned=len(records),
        sheet_url=sheet_url,
        top_industries={k: int(v) for k, v in counts.head(5).items()},
        records=records,
    )

