"""Batch text-to-image proxy for WaveSpeed.

One POST /generate call submits every prompt, polls WaveSpeed until each job
finishes or the deadline passes, and returns the image URLs together.
"""

import asyncio
import logging
import os
import time
from pathlib import Path
from typing import Annotated, Literal

import httpx
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field, field_validator

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

API_ROOT = "https://api.wavespeed.ai/api/v3"
DEFAULT_MODEL = "google/nano-banana-pro/text-to-image"
# Terminal provider statuses. "completed" is handled separately.
PROVIDER_FAILURE = {"failed", "error", "cancelled", "timeout", "deleted"}
# Safe to retry on the poll GET. Submit POSTs are not retried on these,
# because WaveSpeed may have accepted and billed the task before the response
# was lost. See https://wavespeed.ai/docs/docs-api
TRANSIENT_STATUS = {408, 429, 500, 502, 503, 504}
PLACEHOLDER_KEYS = {
    "your_wavespeed_api_key_here",
    "YOUR_KEY",
    "YOUR_KEY_HERE",
}
DOTENV_KEYS = {
    "WAVESPEED_API_KEY",
    "WAVESPEED_MODEL",
    "POLL_INTERVAL_SECONDS",
    "POLL_TIMEOUT_SECONDS",
    "POLL_BACKOFF_FACTOR",
    "POLL_INTERVAL_MAX_SECONDS",
    "HTTP_TIMEOUT_SECONDS",
    "MAX_PROMPTS",
    "MAX_CONCURRENCY",
    "MAX_RETRIES",
    "RETRY_BACKOFF_SECONDS",
}
MAX_PROMPT_CHARS = 4000
POLL_TIMEOUT_ERROR = "Polling timed out before WaveSpeed finished the job."


def _load_dotenv(path: Path | None = None) -> None:
    """Load a local .env without overriding real environment variables.

    Only the keys this service understands are applied, so a stray PATH= in
    a developer's .env cannot change the process.
    """
    env_path = path or Path(".env")
    if not env_path.is_file():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key not in DOTENV_KEYS or key in os.environ:
            continue
        os.environ[key] = value.strip().strip('"').strip("'")


def _setting_float(name: str, default: float, *, minimum: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        value = default
    else:
        try:
            value = float(raw)
        except ValueError as exc:
            raise RuntimeError(f"{name} must be a number") from exc
    if value < minimum:
        raise RuntimeError(f"{name} must be >= {minimum} (got {value})")
    return value


def _setting_int(name: str, default: int, *, minimum: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        value = default
    else:
        try:
            value = int(raw)
        except ValueError as exc:
            raise RuntimeError(f"{name} must be an integer") from exc
    if value < minimum:
        raise RuntimeError(f"{name} must be >= {minimum} (got {value})")
    return value


_load_dotenv()

POLL_INTERVAL = _setting_float("POLL_INTERVAL_SECONDS", 2.0, minimum=0.1)
POLL_TIMEOUT = _setting_float("POLL_TIMEOUT_SECONDS", 300.0, minimum=1.0)
POLL_BACKOFF_FACTOR = _setting_float("POLL_BACKOFF_FACTOR", 1.5, minimum=1.0)
POLL_INTERVAL_MAX = _setting_float("POLL_INTERVAL_MAX_SECONDS", 10.0, minimum=0.1)
HTTP_TIMEOUT = _setting_float("HTTP_TIMEOUT_SECONDS", 30.0, minimum=1.0)
MAX_PROMPTS = _setting_int("MAX_PROMPTS", 10, minimum=1)
MAX_CONCURRENCY = _setting_int("MAX_CONCURRENCY", 5, minimum=1)
# Extra attempts after the first poll failure. 2 means up to 3 tries.
MAX_RETRIES = _setting_int("MAX_RETRIES", 2, minimum=0)
RETRY_BACKOFF_SECONDS = _setting_float("RETRY_BACKOFF_SECONDS", 1.0, minimum=0.1)

if POLL_INTERVAL_MAX < POLL_INTERVAL:
    raise RuntimeError("POLL_INTERVAL_MAX_SECONDS must be >= POLL_INTERVAL_SECONDS")


app = FastAPI(
    title="WaveSpeed AI Image Generator",
    description=(
        "Submits a batch of text prompts to WaveSpeed and returns when every "
        "job has completed, failed, or timed out."
    ),
    version="1.1.0",
)


class GenerateRequest(BaseModel):
    prompts: list[str] = Field(
        ...,
        min_length=1,
        description="Text prompts. results[i] matches prompts[i]. Whitespace is trimmed.",
    )
    seed: int = Field(-1, description="RNG seed. -1 lets WaveSpeed choose a random seed.")
    size: str = Field("1024*1024", description="Width*height in pixels, for example 1024*1024.")

    @field_validator("prompts")
    @classmethod
    def check_prompts(cls, prompts: list[str]) -> list[str]:
        if len(prompts) > MAX_PROMPTS:
            raise ValueError(f"At most {MAX_PROMPTS} prompts per request.")
        cleaned: list[str] = []
        for prompt in prompts:
            text = prompt.strip()
            if not text:
                raise ValueError("Prompts must not be empty.")
            if len(text) > MAX_PROMPT_CHARS:
                raise ValueError(f"Each prompt must be at most {MAX_PROMPT_CHARS} characters.")
            cleaned.append(text)
        return cleaned


class ImageResult(BaseModel):
    prompt: str
    status: Literal["completed", "failed", "timeout"]
    urls: list[str] = Field(default_factory=list)
    error: str | None = None


class GenerateResponse(BaseModel):
    results: list[ImageResult]


def _usable_key(value: str | None) -> str:
    key = (value or "").strip()
    if key in PLACEHOLDER_KEYS:
        return ""
    return key


def resolve_api_key(header_value: str | None) -> str:
    """Header wins. WAVESPEED_API_KEY is the fallback. Placeholder values count as unset."""
    header_key = _usable_key(header_value)
    if header_key:
        return header_key
    env_key = _usable_key(os.environ.get("WAVESPEED_API_KEY"))
    if env_key:
        return env_key
    raise HTTPException(
        status_code=401,
        detail=(
            "Missing WaveSpeed API key. Send the X-WaveSpeed-Api-Key header "
            "or set WAVESPEED_API_KEY on the service."
        ),
    )


def wavespeed_model() -> str:
    model = os.environ.get("WAVESPEED_MODEL", DEFAULT_MODEL).strip().strip("/")
    if not model or "://" in model or ".." in model or any(char in model for char in " \t?#"):
        raise HTTPException(
            status_code=500,
            detail="WAVESPEED_MODEL is not a valid WaveSpeed model id.",
        )
    return model


def _submit_url() -> str:
    return f"{API_ROOT}/{wavespeed_model()}"


def _result_url(prediction_id: str) -> str:
    if not prediction_id or any(char in prediction_id for char in "/\\?#"):
        raise ValueError("WaveSpeed returned an invalid prediction id.")
    return f"{API_ROOT}/predictions/{prediction_id}/result"


def _auth_headers(api_key: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }


def _backoff_seconds(attempt: int, response: httpx.Response | None) -> float:
    """Exponential backoff, honoring a numeric Retry-After up to 60 seconds."""
    if response is not None:
        retry_after = response.headers.get("Retry-After", "").strip()
        if retry_after:
            try:
                parsed = float(retry_after)
            except ValueError:
                parsed = -1
            if parsed >= 0:
                return min(parsed, 60.0)
    base = max(RETRY_BACKOFF_SECONDS, 0.1)
    return min(base * (2**attempt), 30.0)


def _retryable(method: str, exc: Exception | None, status: int | None) -> bool:
    """Poll GETs retry on transient HTTP failures. Submits only retry if we never connected."""
    if method.upper() != "GET":
        return isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout)
    if exc is not None:
        return isinstance(exc, httpx.TransportError | httpx.TimeoutException)
    return status in TRANSIENT_STATUS


async def _request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    api_key: str,
    *,
    json_body: dict | None = None,
) -> httpx.Response:
    attempts = MAX_RETRIES + 1
    for attempt in range(attempts):
        response: httpx.Response | None = None
        try:
            response = await client.request(
                method,
                url,
                headers=_auth_headers(api_key),
                json=json_body,
            )
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            if attempt + 1 < attempts and _retryable(method, exc, None):
                delay = _backoff_seconds(attempt, None)
                logger.warning(
                    "%s %s failed (%s); retry %s/%s in %.1fs",
                    method,
                    url,
                    type(exc).__name__,
                    attempt + 1,
                    MAX_RETRIES,
                    delay,
                )
                await asyncio.sleep(delay)
                continue
            raise

        if (
            response.status_code in TRANSIENT_STATUS
            and attempt + 1 < attempts
            and _retryable(method, None, response.status_code)
        ):
            delay = _backoff_seconds(attempt, response)
            logger.warning(
                "%s %s returned %s; retry %s/%s in %.1fs",
                method,
                url,
                response.status_code,
                attempt + 1,
                MAX_RETRIES,
                delay,
            )
            await asyncio.sleep(delay)
            continue

        response.raise_for_status()
        return response

    raise RuntimeError("request failed without a response")


async def _submit_job(
    client: httpx.AsyncClient,
    api_key: str,
    prompt: str,
    seed: int,
    size: str,
) -> str:
    payload = {
        "enable_base64_output": False,
        "enable_sync_mode": False,
        "prompt": prompt,
        "seed": seed,
        "size": size,
    }
    logger.info("Submitting job for prompt: %s", prompt[:80])
    response = await _request(client, "POST", _submit_url(), api_key, json_body=payload)
    try:
        body = response.json()
    except ValueError as exc:
        raise ValueError("WaveSpeed submit response was not JSON.") from exc
    prediction_id = str((body.get("data") or {}).get("id") or "")
    if not prediction_id:
        raise ValueError("WaveSpeed submit response did not include a prediction id.")
    logger.info("Job submitted. prediction_id=%s", prediction_id)
    return prediction_id


async def _poll_until_done(
    client: httpx.AsyncClient,
    api_key: str,
    prediction_id: str,
) -> dict:
    """Poll until a terminal status, or until POLL_TIMEOUT seconds have elapsed.

    The wait starts at POLL_INTERVAL and grows by POLL_BACKOFF_FACTOR up to
    POLL_INTERVAL_MAX, so a long job is not polled every two seconds forever.
    A single slow HTTP call is retried inside _request and does not, by itself,
    mean the WaveSpeed task failed.
    """
    url = _result_url(prediction_id)
    elapsed = 0.0
    interval = POLL_INTERVAL
    cap = max(POLL_INTERVAL_MAX, POLL_INTERVAL)

    while elapsed < POLL_TIMEOUT:
        wait = min(interval, POLL_TIMEOUT - elapsed)
        if wait <= 0:
            break
        await asyncio.sleep(wait)
        elapsed += wait

        response = await _request(client, "GET", url, api_key)
        try:
            body = response.json()
        except ValueError:
            return {
                "data": {
                    "status": "failed",
                    "outputs": [],
                    "error": "WaveSpeed returned a non-JSON result.",
                }
            }

        status = str((body.get("data") or {}).get("status", ""))
        logger.info(
            "prediction_id=%s status=%s elapsed_s=%.0f",
            prediction_id,
            status,
            elapsed,
        )
        if status == "completed" or status in PROVIDER_FAILURE:
            return body

        interval = min(interval * POLL_BACKOFF_FACTOR, cap)

    return {"data": {"status": "timeout", "outputs": [], "error": POLL_TIMEOUT_ERROR}}


def _urls_from(data: dict) -> list[str]:
    outputs = data.get("outputs") or []
    if isinstance(outputs, str):
        return [outputs]
    if not isinstance(outputs, list):
        return []
    return [str(item) for item in outputs]


async def _generate_one(
    client: httpx.AsyncClient,
    api_key: str,
    prompt: str,
    seed: int,
    size: str,
) -> ImageResult:
    """Submit and poll one prompt. Failures stay on this item; the batch still returns."""
    started = time.perf_counter()
    try:
        prediction_id = await _submit_job(client, api_key, prompt, seed, size)
        result = await _poll_until_done(client, api_key, prediction_id)
        data = result.get("data") or {}
        status = str(data.get("status", ""))
        elapsed = time.perf_counter() - started

        if status == "completed":
            logger.info("prompt done status=completed elapsed_s=%.1f", elapsed)
            return ImageResult(prompt=prompt, status="completed", urls=_urls_from(data))

        # Our poll loop uses status "timeout" for its own deadline. A timeout
        # reported by WaveSpeed itself is a failed prediction.
        if status == "timeout" and data.get("error") == POLL_TIMEOUT_ERROR:
            logger.info("prompt done status=timeout elapsed_s=%.1f", elapsed)
            return ImageResult(prompt=prompt, status="timeout", error=POLL_TIMEOUT_ERROR)

        error = (
            data.get("error") or result.get("message") or f"WaveSpeed status: {status or 'unknown'}"
        )
        logger.info("prompt done status=failed elapsed_s=%.1f", elapsed)
        return ImageResult(prompt=prompt, status="failed", error=str(error))
    except httpx.HTTPStatusError as exc:
        detail = exc.response.text[:300]
        logger.error("HTTP error for prompt '%s': %s", prompt[:80], exc)
        return ImageResult(
            prompt=prompt,
            status="failed",
            error=f"WaveSpeed HTTP {exc.response.status_code}: {detail}",
        )
    except Exception as exc:
        logger.error("Unexpected error for prompt '%s': %s", prompt[:80], exc)
        return ImageResult(prompt=prompt, status="failed", error=str(exc))


@app.get("/health")
async def health():
    """Cloud Run readiness / liveness probe. Does not check WaveSpeed."""
    return {"status": "ok"}


@app.post("/generate", response_model=GenerateResponse)
async def generate(
    request: GenerateRequest,
    x_wavespeed_api_key: Annotated[
        str | None,
        Header(
            alias="X-WaveSpeed-Api-Key",
            description=(
                "WaveSpeed API key. Falls back to the WAVESPEED_API_KEY environment variable."
            ),
        ),
    ] = None,
):
    """
    Submit every prompt concurrently (capped by MAX_CONCURRENCY), poll each job,
    and return once all of them have completed, failed, or timed out.

    One bad prompt does not fail the HTTP call. Read each item's status.
    """
    api_key = resolve_api_key(x_wavespeed_api_key)
    model = wavespeed_model()
    logger.info("generate prompts=%s model=%s", len(request.prompts), model)

    timeout = httpx.Timeout(HTTP_TIMEOUT, connect=min(10.0, HTTP_TIMEOUT))
    semaphore = asyncio.Semaphore(max(1, MAX_CONCURRENCY))

    async with httpx.AsyncClient(timeout=timeout) as client:

        async def run(prompt: str) -> ImageResult:
            async with semaphore:
                return await _generate_one(client, api_key, prompt, request.seed, request.size)

        results = await asyncio.gather(*(run(prompt) for prompt in request.prompts))

    return GenerateResponse(results=list(results))
