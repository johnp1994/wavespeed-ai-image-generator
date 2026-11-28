"""HTTP contract for /health and /generate. WaveSpeed is mocked."""

import asyncio

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

import main

# Captured before the autouse fixture replaces asyncio.sleep with a no-op.
_REAL_SLEEP = asyncio.sleep

SUBMIT_URL = "https://api.wavespeed.ai/api/v3/google/nano-banana-pro/text-to-image"
KEY_HEADER = {"X-WaveSpeed-Api-Key": "header-key"}


def _result_url(prediction_id: str) -> str:
    return f"https://api.wavespeed.ai/api/v3/predictions/{prediction_id}/result"


def _created(prediction_id: str) -> httpx.Response:
    body = {"code": 200, "data": {"id": prediction_id, "status": "created"}}
    return httpx.Response(200, json=body)


def _completed(url: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={"code": 200, "data": {"status": "completed", "outputs": [url]}},
    )


def _processing() -> httpx.Response:
    return httpx.Response(200, json={"code": 200, "data": {"status": "processing", "outputs": []}})


@pytest.fixture
def client():
    with TestClient(main.app) as test_client:
        yield test_client


@pytest.fixture(autouse=True)
def _quiet_and_fast(monkeypatch):
    """No real sleeps, and no key leaked in from the developer environment or a local .env."""

    async def instant(_seconds: float = 0, *_args, **_kwargs):
        return None

    monkeypatch.setattr(main.asyncio, "sleep", instant)
    monkeypatch.delenv("WAVESPEED_API_KEY", raising=False)
    monkeypatch.delenv("WAVESPEED_MODEL", raising=False)


def test_health(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_missing_key_is_401_not_422(client):
    response = client.post("/generate", json={"prompts": ["a sunset over mountains"]})
    assert response.status_code == 401
    assert "X-WaveSpeed-Api-Key" in response.json()["detail"]
    assert "WAVESPEED_API_KEY" in response.json()["detail"]


def test_empty_prompts_are_422(client):
    response = client.post("/generate", json={"prompts": []}, headers=KEY_HEADER)
    assert response.status_code == 422


def test_blank_prompt_is_422(client):
    response = client.post("/generate", json={"prompts": ["   "]}, headers=KEY_HEADER)
    assert response.status_code == 422


def test_prompt_cap(monkeypatch, client):
    monkeypatch.setattr(main, "MAX_PROMPTS", 2)
    response = client.post(
        "/generate",
        json={"prompts": ["one", "two", "three"]},
        headers=KEY_HEADER,
    )
    assert response.status_code == 422


def test_oversized_prompt_is_422(client):
    response = client.post(
        "/generate",
        json={"prompts": ["x" * (main.MAX_PROMPT_CHARS + 1)]},
        headers=KEY_HEADER,
    )
    assert response.status_code == 422


@respx.mock
def test_header_key_submits_and_polls(client):
    respx.post(SUBMIT_URL).mock(return_value=_created("pred-1"))
    respx.get(_result_url("pred-1")).mock(return_value=_completed("https://example.com/a.png"))

    response = client.post(
        "/generate",
        json={"prompts": ["  a sunset over mountains  "], "seed": -1, "size": "1024*1024"},
        headers=KEY_HEADER,
    )

    assert response.status_code == 200
    body = response.json()
    assert body["results"] == [
        {
            "prompt": "a sunset over mountains",
            "status": "completed",
            "urls": ["https://example.com/a.png"],
            "error": None,
        }
    ]
    submit = respx.calls[0].request
    assert submit.headers["Authorization"] == "Bearer header-key"
    assert submit.headers["Content-Type"] == "application/json"
    sent = submit.content.decode()
    assert "a sunset over mountains" in sent
    assert "1024*1024" in sent


@respx.mock
def test_env_key_is_the_fallback(monkeypatch, client):
    monkeypatch.setenv("WAVESPEED_API_KEY", "env-key")
    respx.post(SUBMIT_URL).mock(return_value=_created("pred-env"))
    respx.get(_result_url("pred-env")).mock(return_value=_completed("https://example.com/env.png"))

    response = client.post("/generate", json={"prompts": ["from env"]})

    assert response.status_code == 200
    assert response.json()["results"][0]["urls"] == ["https://example.com/env.png"]
    assert respx.calls[0].request.headers["Authorization"] == "Bearer env-key"


@respx.mock
def test_header_wins_over_env(monkeypatch, client):
    monkeypatch.setenv("WAVESPEED_API_KEY", "env-key")
    respx.post(SUBMIT_URL).mock(return_value=_created("pred-h"))
    respx.get(_result_url("pred-h")).mock(return_value=_completed("https://example.com/h.png"))

    response = client.post("/generate", json={"prompts": ["header wins"]}, headers=KEY_HEADER)

    assert response.status_code == 200
    assert respx.calls[0].request.headers["Authorization"] == "Bearer header-key"


@respx.mock
def test_placeholder_env_does_not_count_as_a_key(monkeypatch, client):
    monkeypatch.setenv("WAVESPEED_API_KEY", "your_wavespeed_api_key_here")
    response = client.post("/generate", json={"prompts": ["forgot to edit .env"]})
    assert response.status_code == 401
    assert respx.calls.call_count == 0


@respx.mock
def test_blank_header_falls_back_to_env(monkeypatch, client):
    monkeypatch.setenv("WAVESPEED_API_KEY", "env-key")
    respx.post(SUBMIT_URL).mock(return_value=_created("pred-blank"))
    respx.get(_result_url("pred-blank")).mock(
        return_value=_completed("https://example.com/blank.png")
    )

    response = client.post(
        "/generate",
        json={"prompts": ["blank header"]},
        headers={"X-WaveSpeed-Api-Key": "   "},
    )

    assert response.status_code == 200
    assert respx.calls[0].request.headers["Authorization"] == "Bearer env-key"


@respx.mock
def test_batch_keeps_order_and_isolates_failures(client):
    respx.post(SUBMIT_URL).mock(side_effect=[_created("id-a"), _created("id-b")])
    respx.get(_result_url("id-a")).mock(return_value=_completed("https://example.com/a.png"))
    respx.get(_result_url("id-b")).mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 200,
                "data": {"status": "failed", "error": "content policy", "outputs": []},
            },
        )
    )

    response = client.post(
        "/generate",
        json={"prompts": ["first prompt", "second prompt"]},
        headers=KEY_HEADER,
    )

    assert response.status_code == 200
    results = response.json()["results"]
    assert [item["prompt"] for item in results] == ["first prompt", "second prompt"]
    assert results[0]["status"] == "completed"
    assert results[0]["urls"] == ["https://example.com/a.png"]
    assert results[1]["status"] == "failed"
    assert results[1]["error"] == "content policy"
    assert results[1]["urls"] == []


@respx.mock
def test_provider_terminal_statuses_stop_the_poll(client):
    respx.post(SUBMIT_URL).mock(return_value=_created("pred-cancel"))
    respx.get(_result_url("pred-cancel")).mock(
        return_value=httpx.Response(
            200,
            json={"data": {"status": "cancelled", "outputs": []}},
        )
    )

    response = client.post("/generate", json={"prompts": ["stop"]}, headers=KEY_HEADER)

    assert response.status_code == 200
    assert response.json()["results"][0]["status"] == "failed"
    assert "cancelled" in response.json()["results"][0]["error"]
    assert respx.calls.call_count == 2  # one submit, one poll, then stop


@respx.mock
def test_poll_timeout(monkeypatch, client):
    monkeypatch.setattr(main, "POLL_INTERVAL", 2.0)
    monkeypatch.setattr(main, "POLL_TIMEOUT", 2.0)
    respx.post(SUBMIT_URL).mock(return_value=_created("pred-slow"))
    respx.get(_result_url("pred-slow")).mock(return_value=_processing())

    response = client.post("/generate", json={"prompts": ["slow"]}, headers=KEY_HEADER)

    assert response.status_code == 200
    item = response.json()["results"][0]
    assert item["status"] == "timeout"
    assert item["urls"] == []
    assert "timed out" in item["error"]


@respx.mock
def test_poll_backoff_grows(monkeypatch, client):
    delays: list[float] = []

    async def record(seconds: float = 0, *_args, **_kwargs):
        delays.append(seconds)

    monkeypatch.setattr(main.asyncio, "sleep", record)
    monkeypatch.setattr(main, "POLL_INTERVAL", 2.0)
    monkeypatch.setattr(main, "POLL_BACKOFF_FACTOR", 2.0)
    monkeypatch.setattr(main, "POLL_INTERVAL_MAX", 10.0)
    monkeypatch.setattr(main, "POLL_TIMEOUT", 100.0)

    respx.post(SUBMIT_URL).mock(return_value=_created("pred-backoff"))
    respx.get(_result_url("pred-backoff")).mock(
        side_effect=[_processing(), _processing(), _completed("https://example.com/late.png")]
    )

    response = client.post("/generate", json={"prompts": ["late"]}, headers=KEY_HEADER)

    assert response.status_code == 200
    assert response.json()["results"][0]["status"] == "completed"
    assert delays == [2.0, 4.0, 8.0]


@respx.mock
def test_get_retries_transient_status_and_honors_retry_after(monkeypatch, client):
    delays: list[float] = []

    async def record(seconds: float = 0, *_args, **_kwargs):
        delays.append(seconds)

    monkeypatch.setattr(main.asyncio, "sleep", record)
    monkeypatch.setattr(main, "POLL_INTERVAL", 2.0)
    monkeypatch.setattr(main, "MAX_RETRIES", 2)

    respx.post(SUBMIT_URL).mock(return_value=_created("pred-retry"))
    respx.get(_result_url("pred-retry")).mock(
        side_effect=[
            httpx.Response(503, headers={"Retry-After": "9"}, json={"message": "unavailable"}),
            _completed("https://example.com/retried.png"),
        ]
    )

    response = client.post("/generate", json={"prompts": ["retry me"]}, headers=KEY_HEADER)

    assert response.status_code == 200
    assert response.json()["results"][0]["urls"] == ["https://example.com/retried.png"]
    assert delays == [2.0, 9.0]
    get_calls = [call for call in respx.calls if call.request.method == "GET"]
    assert len(get_calls) == 2


@respx.mock
def test_get_failure_after_retries_is_a_failed_item(monkeypatch, client):
    monkeypatch.setattr(main, "MAX_RETRIES", 1)
    route = respx.get(_result_url("pred-down"))
    route.mock(return_value=httpx.Response(502, text="bad gateway"))
    respx.post(SUBMIT_URL).mock(return_value=_created("pred-down"))

    response = client.post("/generate", json={"prompts": ["down"]}, headers=KEY_HEADER)

    assert response.status_code == 200
    item = response.json()["results"][0]
    assert item["status"] == "failed"
    assert "502" in item["error"]
    assert route.call_count == 2  # first try + 1 retry


@respx.mock
def test_submit_http_500_is_not_retried(client):
    route = respx.post(SUBMIT_URL).mock(return_value=httpx.Response(500, text="nope"))

    response = client.post(
        "/generate",
        json={"prompts": ["do not double bill"]},
        headers=KEY_HEADER,
    )

    assert response.status_code == 200
    assert response.json()["results"][0]["status"] == "failed"
    assert route.call_count == 1


@respx.mock
def test_submit_retries_connect_error_then_succeeds(monkeypatch, client):
    monkeypatch.setattr(main, "MAX_RETRIES", 1)
    respx.post(SUBMIT_URL).mock(
        side_effect=[
            httpx.ConnectError("connection refused"),
            _created("pred-connect"),
        ]
    )
    respx.get(_result_url("pred-connect")).mock(
        return_value=_completed("https://example.com/connected.png")
    )

    response = client.post("/generate", json={"prompts": ["connect"]}, headers=KEY_HEADER)

    assert response.status_code == 200
    assert response.json()["results"][0]["urls"] == ["https://example.com/connected.png"]
    post_calls = [call for call in respx.calls if call.request.method == "POST"]
    assert len(post_calls) == 2


@respx.mock
def test_model_is_configurable(monkeypatch, client):
    monkeypatch.setenv("WAVESPEED_MODEL", "wavespeed-ai/z-image/turbo")
    custom = "https://api.wavespeed.ai/api/v3/wavespeed-ai/z-image/turbo"
    respx.post(custom).mock(return_value=_created("pred-model"))
    respx.get(_result_url("pred-model")).mock(return_value=_completed("https://example.com/m.png"))

    response = client.post("/generate", json={"prompts": ["custom model"]}, headers=KEY_HEADER)

    assert response.status_code == 200
    assert respx.calls[0].request.url == custom


@respx.mock
def test_invalid_model_does_not_call_wavespeed(monkeypatch, client):
    monkeypatch.setenv("WAVESPEED_MODEL", "https://evil.example/steal")
    response = client.post("/generate", json={"prompts": ["nope"]}, headers=KEY_HEADER)
    assert response.status_code == 500
    assert respx.calls.call_count == 0


@respx.mock
def test_non_json_submit_is_a_failed_item(client):
    respx.post(SUBMIT_URL).mock(return_value=httpx.Response(200, text="<html>nope</html>"))

    response = client.post("/generate", json={"prompts": ["html"]}, headers=KEY_HEADER)

    assert response.status_code == 200
    assert response.json()["results"][0]["status"] == "failed"


@respx.mock
def test_missing_prediction_id_is_a_failed_item(client):
    respx.post(SUBMIT_URL).mock(return_value=httpx.Response(200, json={"data": {}}))

    response = client.post("/generate", json={"prompts": ["no id"]}, headers=KEY_HEADER)

    assert response.status_code == 200
    assert "prediction id" in response.json()["results"][0]["error"]


def test_openapi_api_key_header_is_optional(client):
    spec = client.get("/openapi.json").json()
    parameters = spec["paths"]["/generate"]["post"]["parameters"]
    header = next(item for item in parameters if item["name"] == "X-WaveSpeed-Api-Key")
    assert header["required"] is False
    assert header["in"] == "header"


@respx.mock
def test_concurrency_cap(monkeypatch, client):
    """Peak in-flight jobs follows MAX_CONCURRENCY, and an uncapped batch overlaps."""
    monkeypatch.setattr(asyncio, "sleep", _REAL_SLEEP)
    prompts = ["a", "b", "c", "d"]

    def run(limit: int) -> int:
        monkeypatch.setattr(main, "MAX_CONCURRENCY", limit)
        state = {"current": 0, "peak": 0}

        async def fake_generate(_client, _api_key, prompt, _seed, _size):
            state["current"] += 1
            state["peak"] = max(state["peak"], state["current"])
            await asyncio.sleep(0)
            state["current"] -= 1
            return main.ImageResult(
                prompt=prompt,
                status="completed",
                urls=["https://example.com/x.png"],
            )

        monkeypatch.setattr(main, "_generate_one", fake_generate)
        response = client.post("/generate", json={"prompts": prompts}, headers=KEY_HEADER)
        assert response.status_code == 200
        assert [item["prompt"] for item in response.json()["results"]] == prompts
        return state["peak"]

    assert run(4) == 4
    assert run(2) == 2
    assert respx.calls.call_count == 0
