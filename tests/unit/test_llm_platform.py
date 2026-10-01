"""Phase 6.0 LLM platform pieces: retry classification, stop-reason handling, cost estimates,
the prompt registry and quota period maths. No network, no database."""

import io
import json
import random
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError, ConnectTimeoutError
from botocore.response import StreamingBody
from botocore.stub import Stubber
from pydantic import BaseModel, ValidationError

from app.modules.ai.policy import PolicyValues
from app.modules.ai.quota import Period, charges_for, next_reset, period_start
from app.platform.llm.bedrock import (
    BedrockClient,
    LLMBlockedError,
    LLMTruncatedError,
)
from app.platform.llm.costs import estimate_cost_usd
from app.platform.llm.prompts import PromptNotFoundError, load_prompt
from app.platform.llm.retry import RetryPolicy, call_with_retry, is_retryable
from tests.conftest import make_settings

MODEL = "apac.amazon.nova-pro-v1:0"


def _client_error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "x"}}, "Converse")


# ── retry ────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "code",
    ["ThrottlingException", "ServiceUnavailableException", "ModelTimeoutException"],
)
def test_transient_aws_errors_are_retryable(code: str) -> None:
    assert is_retryable(_client_error(code))


@pytest.mark.parametrize("code", ["ValidationException", "AccessDeniedException"])
def test_request_and_permission_errors_are_not_retryable(code: str) -> None:
    assert not is_retryable(_client_error(code))


def test_timeouts_retry_but_arbitrary_errors_do_not() -> None:
    assert is_retryable(ConnectTimeoutError(endpoint_url="https://x"))
    assert not is_retryable(RuntimeError("bug"))


def test_retry_is_bounded_and_reraises_the_last_error() -> None:
    calls = 0
    sleeps: list[float] = []

    def always_throttled() -> None:
        nonlocal calls
        calls += 1
        raise _client_error("ThrottlingException")

    with pytest.raises(ClientError):
        call_with_retry(always_throttled, RetryPolicy(max_attempts=3), sleep=sleeps.append)
    assert calls == 3
    assert len(sleeps) == 2  # no sleep after the final attempt


def test_non_retryable_error_is_raised_on_the_first_attempt() -> None:
    calls = 0

    def invalid() -> None:
        nonlocal calls
        calls += 1
        raise _client_error("ValidationException")

    with pytest.raises(ClientError):
        call_with_retry(invalid, RetryPolicy(max_attempts=5), sleep=lambda _s: None)
    assert calls == 1


def test_retry_succeeds_when_a_later_attempt_works() -> None:
    results: Iterator[ClientError | str] = iter([_client_error("ThrottlingException"), "ok"])

    def flaky() -> str:
        value = next(results)
        if isinstance(value, Exception):
            raise value
        return value

    assert call_with_retry(flaky, RetryPolicy(max_attempts=3), sleep=lambda _s: None) == "ok"


def test_backoff_delay_is_capped_and_jittered() -> None:
    policy = RetryPolicy(max_attempts=10, base_delay_seconds=1.0, max_delay_seconds=4.0)
    rng = random.Random(7)
    for attempt in range(1, 9):
        assert 0 <= policy.delay(attempt, rng) <= 4.0


def test_retry_policy_rejects_zero_attempts() -> None:
    with pytest.raises(ValueError, match="max_attempts"):
        RetryPolicy(max_attempts=0)


# ── stop reasons through BedrockClient ───────────────────────────────────────────────────────


class Answer(BaseModel):
    text: str


@pytest.fixture
def runtime() -> Iterator[tuple[BedrockClient, Stubber]]:
    raw = boto3.client(
        "bedrock-runtime",
        region_name="ap-south-1",
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
    )
    settings = make_settings(BEDROCK_MAX_ATTEMPTS=3, BEDROCK_RETRY_BASE_SECONDS=0.001)
    with Stubber(raw) as stubber:
        yield BedrockClient(settings, client=raw), stubber
        stubber.assert_no_pending_responses()


def _response(content: list[dict[str, Any]], stop_reason: str) -> dict[str, Any]:
    return {
        "output": {"message": {"role": "assistant", "content": content}},
        "stopReason": stop_reason,
        "usage": {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15},
        "metrics": {"latencyMs": 100},
    }


def test_throttling_then_success_is_retried(runtime: tuple[BedrockClient, Stubber]) -> None:
    client, stubber = runtime
    stubber.add_client_error("converse", "ThrottlingException")
    stubber.add_response("converse", _response([{"text": "hello"}], "end_turn"))
    assert client.converse_text(model_id=MODEL, system="s", user_text="u").text == "hello"


def test_validation_error_is_not_retried(runtime: tuple[BedrockClient, Stubber]) -> None:
    client, stubber = runtime
    stubber.add_client_error("converse", "ValidationException")
    with pytest.raises(ClientError):
        client.converse_text(model_id=MODEL, system="s", user_text="u")


def test_max_tokens_on_structured_output_is_a_truncation_error(
    runtime: tuple[BedrockClient, Stubber],
) -> None:
    client, stubber = runtime
    stubber.add_response(
        "converse",
        _response(
            [{"toolUse": {"toolUseId": "1", "name": "record_output", "input": {"te": "cut"}}}],
            "max_tokens",
        ),
    )
    with pytest.raises(LLMTruncatedError):
        client.converse_structured(model_id=MODEL, system="s", user_text="u", output_model=Answer)


@pytest.mark.parametrize("reason", ["guardrail_intervened", "content_filtered"])
def test_provider_blocks_are_not_retried_and_are_typed(
    runtime: tuple[BedrockClient, Stubber], reason: str
) -> None:
    client, stubber = runtime
    stubber.add_response("converse", _response([{"text": "..."}], reason))
    with pytest.raises(LLMBlockedError):
        client.converse_text(model_id=MODEL, system="s", user_text="u")


def test_embed_retries_throttling(runtime: tuple[BedrockClient, Stubber]) -> None:
    client, stubber = runtime
    body = json.dumps({"embedding": [0.1] * 256}).encode()
    stubber.add_client_error("invoke_model", "ThrottlingException")
    stubber.add_response(
        "invoke_model",
        {
            "body": StreamingBody(io.BytesIO(body), len(body)),
            "contentType": "application/json",
        },
    )
    vector = client.embed("text", model_id="amazon.titan-embed-text-v2:0", expected_dimensions=256)
    assert len(vector) == 256


# ── cost ─────────────────────────────────────────────────────────────────────────────────────


def test_cost_uses_base_model_price_for_inference_profiles() -> None:
    cost = estimate_cost_usd(MODEL, input_tokens=1_000_000, output_tokens=1_000_000)
    assert cost == Decimal("4.000000")  # 0.80 in + 3.20 out


def test_cached_reads_are_cheaper_than_fresh_input() -> None:
    fresh = estimate_cost_usd(MODEL, input_tokens=1_000_000, output_tokens=0)
    cached = estimate_cost_usd(MODEL, input_tokens=0, output_tokens=0, cache_read_tokens=1_000_000)
    assert fresh is not None
    assert cached is not None
    assert cached < fresh


def test_unpriced_model_is_unknown_not_zero() -> None:
    assert estimate_cost_usd("vendor.unknown-v1", input_tokens=10, output_tokens=10) is None


# ── prompt registry ──────────────────────────────────────────────────────────────────────────


def test_prompt_registry_picks_latest_and_hashes_content(tmp_path: Path) -> None:
    (tmp_path / "gen").mkdir()
    (tmp_path / "gen" / "v1.md").write_text("old", encoding="utf-8")
    (tmp_path / "gen" / "v2.md").write_text("new", encoding="utf-8")
    latest = load_prompt("gen", root=tmp_path)
    assert (latest.version, latest.text, latest.label) == (2, "new", "gen/v2")
    assert load_prompt("gen", 1, root=tmp_path).text == "old"
    assert len(latest.sha256) == 64
    assert latest.sha256 != load_prompt("gen", 1, root=tmp_path).sha256


def test_prompt_registry_rejects_unknown_and_traversal(tmp_path: Path) -> None:
    (tmp_path / "gen").mkdir()
    (tmp_path / "gen" / "v1.md").write_text("x", encoding="utf-8")
    for name, version in [("missing", None), ("gen", 9), ("../gen", None), ("Gen", None)]:
        with pytest.raises(PromptNotFoundError):
            load_prompt(name, version, root=tmp_path)


# ── policy values & quota periods ────────────────────────────────────────────────────────────


def test_policy_defaults_are_valid_and_unset_thresholds_count_as_uncalibrated() -> None:
    values = PolicyValues()
    assert values.auto_publish is False
    assert values.thresholds_calibrated is True  # Phase 6.2 provisional calibration
    assert PolicyValues(dup_threshold=None).thresholds_calibrated is False
    assert PolicyValues(dup_threshold=0.9, pyq_similarity_threshold=0.88).thresholds_calibrated


def test_policy_rejects_unknown_fields_and_out_of_range_values() -> None:
    with pytest.raises(ValidationError):
        PolicyValues(dup_treshold=0.9)  # type: ignore[call-arg]  # typo must not be ignored
    with pytest.raises(ValidationError):
        PolicyValues(dup_threshold=1.5)
    with pytest.raises(ValidationError):
        PolicyValues(free_monthly_units=-1)


def test_periods_roll_over_at_ist_midnight_not_utc() -> None:
    # 19:00 UTC on Jan 31 is already 00:30 IST on Feb 1.
    now = datetime(2026, 1, 31, 19, 0, tzinfo=UTC)
    assert period_start(Period.DAILY, now).isoformat() == "2026-02-01"
    assert period_start(Period.MONTHLY, now).isoformat() == "2026-02-01"
    # 17:00 UTC is 22:30 IST on Jan 31: still January.
    earlier = datetime(2026, 1, 31, 17, 0, tzinfo=UTC)
    assert period_start(Period.MONTHLY, earlier).isoformat() == "2026-01-01"


def test_next_reset_handles_month_and_year_ends() -> None:
    dec = datetime(2026, 12, 15, 6, 0, tzinfo=UTC)
    assert next_reset(Period.MONTHLY, dec).date().isoformat() == "2027-01-01"
    assert next_reset(Period.DAILY, dec).date().isoformat() == "2026-12-16"


def test_charges_for_paying_and_free_students() -> None:
    exam = uuid.uuid4()
    policy = PolicyValues(free_monthly_units=2, exam_daily_units=7)
    [paid] = charges_for(policy, exam, has_exam_access=True)
    [free] = charges_for(policy, exam, has_exam_access=False)
    assert (paid.quota_key, paid.limit, paid.period) == (f"exam:{exam}:daily", 7, Period.DAILY)
    assert (free.quota_key, free.limit, free.period) == ("free_monthly", 2, Period.MONTHLY)
