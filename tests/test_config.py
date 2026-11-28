"""Settings and .env loading. No network."""

import os

import pytest

import main


def test_dotenv_loads_known_keys_without_overriding_or_touching_path(tmp_path):
    watched = ("WAVESPEED_API_KEY", "WAVESPEED_MODEL", "POLL_INTERVAL_SECONDS", "PATH")
    saved = {key: os.environ.get(key) for key in watched}
    try:
        os.environ["WAVESPEED_API_KEY"] = "already-set"
        os.environ.pop("WAVESPEED_MODEL", None)
        os.environ.pop("POLL_INTERVAL_SECONDS", None)

        env_file = tmp_path / ".env"
        env_file.write_text(
            "\n".join(
                [
                    "# comment",
                    "WAVESPEED_API_KEY=from-file",
                    'WAVESPEED_MODEL="wavespeed-ai/z-image/turbo"',
                    "POLL_INTERVAL_SECONDS=9",
                    "PATH=/tmp/should-not-apply",
                    "NOT_A_REAL_SETTING=1",
                    "",
                ]
            ),
            encoding="utf-8",
        )

        main._load_dotenv(env_file)

        assert os.environ["WAVESPEED_API_KEY"] == "already-set"
        assert os.environ["WAVESPEED_MODEL"] == "wavespeed-ai/z-image/turbo"
        assert os.environ["POLL_INTERVAL_SECONDS"] == "9"
        assert os.environ.get("PATH") == saved["PATH"]
        assert "NOT_A_REAL_SETTING" not in os.environ
    finally:
        os.environ.pop("NOT_A_REAL_SETTING", None)
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_dotenv_missing_file_is_a_no_op(tmp_path):
    main._load_dotenv(tmp_path / "does-not-exist.env")


def test_setting_int_rejects_garbage(monkeypatch):
    monkeypatch.setenv("MAX_PROMPTS", "many")
    with pytest.raises(RuntimeError, match="integer"):
        main._setting_int("MAX_PROMPTS", 10, minimum=1)


def test_setting_float_rejects_below_minimum(monkeypatch):
    monkeypatch.setenv("HTTP_TIMEOUT_SECONDS", "0")
    with pytest.raises(RuntimeError, match=">="):
        main._setting_float("HTTP_TIMEOUT_SECONDS", 30.0, minimum=1.0)


def test_backoff_honors_retry_after_and_caps_it():
    response = main.httpx.Response(429, headers={"Retry-After": "90"})
    assert main._backoff_seconds(0, response) == 60.0


def test_backoff_ignores_non_numeric_retry_after(monkeypatch):
    monkeypatch.setattr(main, "RETRY_BACKOFF_SECONDS", 1.0)
    response = main.httpx.Response(429, headers={"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"})
    assert main._backoff_seconds(0, response) == 1.0
    assert main._backoff_seconds(2, None) == 4.0


def test_submit_retries_only_when_the_connection_never_opened():
    assert main._retryable("POST", main.httpx.ConnectError("refused"), None) is True
    assert main._retryable("POST", main.httpx.ConnectTimeout("slow"), None) is True
    assert main._retryable("POST", main.httpx.ReadTimeout("late"), None) is False
    assert main._retryable("POST", None, 500) is False
    assert main._retryable("POST", None, 429) is False
    assert main._retryable("GET", None, 503) is True
    assert main._retryable("GET", main.httpx.ReadTimeout("late"), None) is True
    assert main._retryable("GET", None, 400) is False


def test_placeholder_and_blank_keys_are_not_usable():
    assert main._usable_key("  your_wavespeed_api_key_here  ") == ""
    assert main._usable_key("YOUR_KEY") == ""
    assert main._usable_key("   ") == ""
    assert main._usable_key("real-key") == "real-key"


def test_model_id_rejects_urls(monkeypatch):
    monkeypatch.setenv("WAVESPEED_MODEL", "https://evil.example/steal")
    with pytest.raises(main.HTTPException) as caught:
        main.wavespeed_model()
    assert caught.value.status_code == 500


def test_default_model_is_the_original_endpoint(monkeypatch):
    monkeypatch.delenv("WAVESPEED_MODEL", raising=False)
    assert main.wavespeed_model() == "google/nano-banana-pro/text-to-image"
    assert main._submit_url().endswith("/google/nano-banana-pro/text-to-image")
