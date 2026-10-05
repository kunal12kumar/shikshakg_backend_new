import pytest
from pydantic import ValidationError

from tests.conftest import SAFE_DEPLOYED, make_settings

STRONG_SECRET = "k" * 48


@pytest.mark.parametrize("env", ["staging", "production"])
def test_deployed_envs_refuse_placeholder_secret(env: str) -> None:
    with pytest.raises(ValidationError, match="placeholder"):
        make_settings(ENV=env, JWT_SECRET_KEY="change-me-" + "x" * 40)


def test_deployed_envs_refuse_short_secret() -> None:
    with pytest.raises(ValidationError, match="at least 32 characters"):
        make_settings(ENV="production", JWT_SECRET_KEY="short")


def test_deployed_envs_refuse_sql_echo() -> None:
    with pytest.raises(ValidationError, match="DB_ECHO"):
        make_settings(ENV="production", JWT_SECRET_KEY=STRONG_SECRET, DB_ECHO=True)


def test_deployed_envs_refuse_wildcard_cors() -> None:
    with pytest.raises(ValidationError, match="CORS_ORIGINS"):
        make_settings(ENV="staging", JWT_SECRET_KEY=STRONG_SECRET, CORS_ORIGINS="*")


def test_local_env_allows_developer_defaults() -> None:
    settings = make_settings(ENV="local", JWT_SECRET_KEY="dev", DB_ECHO=True)
    assert settings.is_deployed is False
    assert settings.log_json is False


def test_production_defaults_to_json_logs_and_hides_docs() -> None:
    settings = make_settings(ENV="production", LOG_JSON=None, **SAFE_DEPLOYED)
    assert settings.log_json is True
    assert settings.docs_enabled is False


def test_deployed_envs_refuse_console_email() -> None:
    # The console sender logs messages, and account emails contain sign-in links.
    with pytest.raises(ValidationError, match="EMAIL_PROVIDER=console"):
        make_settings(ENV="production", **{**SAFE_DEPLOYED, "EMAIL_PROVIDER": "console"})


def test_deployed_envs_require_a_resend_key() -> None:
    with pytest.raises(ValidationError, match="RESEND_API_KEY"):
        make_settings(ENV="staging", **{**SAFE_DEPLOYED, "RESEND_API_KEY": None})


def test_deployed_envs_require_https_links() -> None:
    with pytest.raises(ValidationError, match="FRONTEND_URL must be https"):
        make_settings(
            ENV="production", **{**SAFE_DEPLOYED, "FRONTEND_URL": "http://shikshag.example"}
        )


def test_google_client_ids_parse_from_comma_separated_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "web-client.apps.googleusercontent.com, second.apps")
    assert make_settings().GOOGLE_CLIENT_ID == [
        "web-client.apps.googleusercontent.com",
        "second.apps",
    ]


def test_frontend_url_trailing_slash_is_removed() -> None:
    assert (
        make_settings(FRONTEND_URL="http://localhost:3000/").FRONTEND_URL == "http://localhost:3000"
    )


def test_database_url_must_use_psycopg_driver() -> None:
    with pytest.raises(ValidationError, match="psycopg"):
        make_settings(DATABASE_URL="postgresql://user:pass@localhost/db")


def test_cors_origins_parse_from_comma_separated_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CORS_ORIGINS", "http://localhost:3000, https://shikshag.in")
    settings = make_settings()
    assert settings.CORS_ORIGINS == ["http://localhost:3000", "https://shikshag.in"]


def test_empty_env_values_mean_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "")
    from app.core.config import Settings

    settings = Settings(  # type: ignore[call-arg]
        _env_file=None,
        DATABASE_URL="postgresql+psycopg://u:p@localhost/db",
        REDIS_URL="redis://localhost:6379/0",
        JWT_SECRET_KEY="dev",
    )
    assert settings.AWS_ACCESS_KEY_ID is None


def test_embedding_dimensions_load_from_env_strings(monkeypatch: pytest.MonkeyPatch) -> None:
    # Env values arrive as strings; this is how production reads them.
    monkeypatch.setenv("EMBEDDING_DIMENSIONS", "512")
    assert make_settings().EMBEDDING_DIMENSIONS == 512


def test_embedding_dimensions_reject_values_titan_v2_cannot_produce(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EMBEDDING_DIMENSIONS", "1536")
    with pytest.raises(ValidationError, match="EMBEDDING_DIMENSIONS must be one of"):
        make_settings()


def test_celery_broker_defaults_to_redis_url() -> None:
    settings = make_settings(REDIS_URL="redis://example:6379/3")
    assert settings.celery_broker_url == "redis://example:6379/3"


# ── the launch gates (phase 21) ─────────────────────────────────────────────────────────────────


def test_a_fully_configured_deployment_starts() -> None:
    for env in ("staging", "production"):
        assert make_settings(ENV=env, **SAFE_DEPLOYED).is_deployed


def test_a_deployment_needs_real_https_cors_origins() -> None:
    for origins in ("", "http://shikshag.example", "https://ok.example,http://bad.example"):
        with pytest.raises(ValidationError, match="CORS_ORIGINS must list the real https origins"):
            make_settings(ENV="staging", **{**SAFE_DEPLOYED, "CORS_ORIGINS": origins})


def test_a_deployment_must_know_it_is_behind_a_proxy() -> None:
    with pytest.raises(ValidationError, match="TRUSTED_PROXY_HOPS must be at least 1"):
        make_settings(ENV="production", **{**SAFE_DEPLOYED, "TRUSTED_PROXY_HOPS": 0})


def test_a_deployment_must_scan_uploads_and_fail_closed() -> None:
    for change in ({"CLAMAV_HOST": None}, {"UPLOAD_SCAN_REQUIRED": False}):
        with pytest.raises(ValidationError, match="UPLOAD_SCAN_REQUIRED=true are required"):
            make_settings(ENV="staging", **{**SAFE_DEPLOYED, **change})


def test_razorpay_settings_come_together_and_production_needs_live_keys() -> None:
    for missing in ("RAZORPAY_KEY_SECRET", "RAZORPAY_WEBHOOK_SECRET", "RAZORPAY_KEY_ID"):
        with pytest.raises(ValidationError, match="must be set together"):
            make_settings(ENV="staging", **{**SAFE_DEPLOYED, missing: None})
    test_key = {**SAFE_DEPLOYED, "RAZORPAY_KEY_ID": "rzp_test_abcdef123456"}
    assert make_settings(ENV="staging", **test_key).is_deployed  # staging may use test keys
    with pytest.raises(ValidationError, match="must be a live key"):
        make_settings(ENV="production", **test_key)
    none = {k: v for k, v in SAFE_DEPLOYED.items() if not k.startswith("RAZORPAY")}
    assert make_settings(ENV="staging", **none).is_deployed  # staging can run without payments
    with pytest.raises(ValidationError, match="required in production"):
        make_settings(ENV="production", **none)


def test_every_problem_is_reported_at_once() -> None:
    with pytest.raises(ValidationError) as caught:
        make_settings(ENV="production", **{**SAFE_DEPLOYED, "CORS_ORIGINS": "", "TRUSTED_PROXY_HOPS": 0, "CLAMAV_HOST": None})
    message = str(caught.value)
    assert all(part in message for part in ("CORS_ORIGINS", "TRUSTED_PROXY_HOPS", "CLAMAV_HOST"))


def test_a_deployment_protects_metrics_or_turns_them_off() -> None:
    with pytest.raises(ValidationError, match="METRICS_TOKEN is required"):
        make_settings(ENV="production", **{**SAFE_DEPLOYED, "METRICS_TOKEN": None})
    off = make_settings(ENV="production", **{**SAFE_DEPLOYED, "METRICS_TOKEN": None, "METRICS_ENABLED": False})
    assert off.is_deployed


def test_a_deployment_must_store_files_in_s3() -> None:
    with pytest.raises(ValidationError, match="STORAGE_BACKEND must be s3"):
        make_settings(ENV="production", **{**SAFE_DEPLOYED, "STORAGE_BACKEND": "local"})


def test_s3_storage_needs_a_bucket() -> None:
    with pytest.raises(ValidationError, match="STORAGE_S3_BUCKET"):
        make_settings(STORAGE_BACKEND="s3", STORAGE_S3_BUCKET=None)
