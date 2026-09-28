import pytest
from pydantic import ValidationError

from tests.conftest import make_settings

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
    settings = make_settings(ENV="production", JWT_SECRET_KEY=STRONG_SECRET, LOG_JSON=None)
    assert settings.log_json is True
    assert settings.docs_enabled is False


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
