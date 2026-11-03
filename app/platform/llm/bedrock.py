"""Thin adapter over boto3 `bedrock-runtime`.

* `converse_structured` gets JSON from Nova through Converse tool use: the Pydantic model's JSON
  schema becomes the tool's input schema, and the returned tool input is re-validated with
  Pydantic. Model output is never trusted just because the model was asked for JSON.
* `embed` calls Titan Text Embeddings V2 via InvokeModel (one text per request), asking for
  normalized vectors of the configured dimension (256, 512 or 1024).

The client is synchronous (boto3). Async callers wrap calls in `asyncio.to_thread`; bulk work
runs in Celery workers under a concurrency limit.
"""

from __future__ import annotations

import copy
import json
import time
from dataclasses import dataclass
from typing import Any, Literal

import boto3
from botocore.config import Config
from pydantic import BaseModel, ValidationError

from app.core.config import Settings
from app.platform.llm.retry import RetryPolicy, call_with_retry

ToolChoice = Literal["tool", "any"]


class LLMError(Exception):
    """A Bedrock call failed or returned something unusable."""


class LLMOutputError(LLMError):
    """The model answered, but not in the required structure."""


class LLMTruncatedError(LLMOutputError):
    """The output hit `max_tokens`. Retrying unchanged fails the same way: the caller should
    ask for less (a smaller batch) or raise the limit."""


class LLMBlockedError(LLMError):
    """A guardrail or content filter stopped the response. Not retried: the run is marked
    failed with this reason."""


_BLOCKED_STOP_REASONS = frozenset({"guardrail_intervened", "content_filtered"})


def _check_stop_reason(stop_reason: str) -> None:
    if stop_reason in _BLOCKED_STOP_REASONS:
        raise LLMBlockedError(f"response stopped by the provider (stopReason={stop_reason})")


@dataclass(frozen=True, slots=True)
class LLMUsage:
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    latency_ms: int


@dataclass(frozen=True, slots=True)
class StructuredResult[T: BaseModel]:
    value: T
    usage: LLMUsage
    stop_reason: str
    model_id: str


@dataclass(frozen=True, slots=True)
class TextResult:
    text: str
    usage: LLMUsage
    stop_reason: str
    model_id: str


def _inline_refs(schema: dict[str, Any]) -> dict[str, Any]:
    """Inline `$ref`/`$defs` so the schema is self-contained; tool schemas with references are
    not reliably supported by every Bedrock model."""
    defs = schema.get("$defs", {})

    def resolve(node: Any) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                target = copy.deepcopy(defs[ref.removeprefix("#/$defs/")])
                return resolve(target)
            return {key: resolve(value) for key, value in node.items() if key != "$defs"}
        if isinstance(node, list):
            return [resolve(item) for item in node]
        return node

    resolved: dict[str, Any] = resolve(schema)
    return resolved


def _usage(response: dict[str, Any], elapsed_ms: int) -> LLMUsage:
    usage = response.get("usage", {})
    metrics = response.get("metrics", {})
    return LLMUsage(
        input_tokens=int(usage.get("inputTokens", 0)),
        output_tokens=int(usage.get("outputTokens", 0)),
        cache_read_tokens=int(usage.get("cacheReadInputTokens", 0)),
        cache_write_tokens=int(usage.get("cacheWriteInputTokens", 0)),
        latency_ms=int(metrics.get("latencyMs", elapsed_ms)),
    )


def _system_blocks(system: str, cache_system: bool) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = [{"text": system}]
    if cache_system:
        blocks.append({"cachePoint": {"type": "default"}})
    return blocks


class BedrockClient:
    def __init__(self, settings: Settings, *, client: Any | None = None) -> None:
        if client is None:
            secret = settings.AWS_SECRET_ACCESS_KEY
            client = boto3.client(
                "bedrock-runtime",
                region_name=settings.AWS_BEDROCK_REGION,
                # None falls back to the default credential chain (IAM task role in ECS).
                aws_access_key_id=settings.AWS_ACCESS_KEY_ID,
                aws_secret_access_key=secret.get_secret_value() if secret else None,
                config=Config(
                    connect_timeout=5,
                    read_timeout=settings.BEDROCK_READ_TIMEOUT_SECONDS,
                    # Retries are ours (call_with_retry), so attempts are counted once.
                    retries={"mode": "standard", "max_attempts": 1},
                ),
            )
        self._client = client
        self._retry = RetryPolicy(
            max_attempts=settings.BEDROCK_MAX_ATTEMPTS,
            base_delay_seconds=settings.BEDROCK_RETRY_BASE_SECONDS,
        )

    def converse_text(
        self,
        *,
        model_id: str,
        system: str,
        user_text: str,
        max_tokens: int = 1024,
        temperature: float = 0.3,
        cache_system: bool = False,
    ) -> TextResult:
        started = time.perf_counter()
        response = call_with_retry(
            lambda: self._client.converse(
                modelId=model_id,
                system=_system_blocks(system, cache_system),
                messages=[{"role": "user", "content": [{"text": user_text}]}],
                inferenceConfig={"maxTokens": max_tokens, "temperature": temperature},
            ),
            self._retry,
        )
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        _check_stop_reason(str(response.get("stopReason", "")))
        blocks = response["output"]["message"]["content"]
        text = "".join(block.get("text", "") for block in blocks)
        return TextResult(
            text=text,
            usage=_usage(response, elapsed_ms),
            stop_reason=str(response.get("stopReason", "")),
            model_id=model_id,
        )

    def converse_structured[T: BaseModel](
        self,
        *,
        model_id: str,
        system: str,
        user_text: str,
        output_model: type[T],
        tool_name: str = "record_output",
        tool_description: str = "Record the requested output.",
        tool_choice: ToolChoice = "tool",
        max_tokens: int = 4096,
        temperature: float = 0.3,
        top_k: int | None = None,
        cache_system: bool = False,
    ) -> StructuredResult[T]:
        """`top_k=1` with `temperature=0` is greedy decoding, which AWS recommends for Nova tool
        use; Nova takes topK through `additionalModelRequestFields`."""
        schema = _inline_refs(output_model.model_json_schema())
        choice: dict[str, Any] = (
            {"tool": {"name": tool_name}} if tool_choice == "tool" else {"any": {}}
        )
        extra: dict[str, Any] = {}
        if top_k is not None:
            extra["additionalModelRequestFields"] = {"inferenceConfig": {"topK": top_k}}
        started = time.perf_counter()
        response = call_with_retry(
            lambda: self._client.converse(
                modelId=model_id,
                system=_system_blocks(system, cache_system),
                messages=[{"role": "user", "content": [{"text": user_text}]}],
                inferenceConfig={"maxTokens": max_tokens, "temperature": temperature},
                toolConfig={
                    "tools": [
                        {
                            "toolSpec": {
                                "name": tool_name,
                                "description": tool_description,
                                "inputSchema": {"json": schema},
                            }
                        }
                    ],
                    "toolChoice": choice,
                },
                **extra,
            ),
            self._retry,
        )
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        stop_reason = str(response.get("stopReason", ""))
        _check_stop_reason(stop_reason)
        if stop_reason == "max_tokens":
            raise LLMTruncatedError(f"output truncated at max_tokens={max_tokens}")
        blocks = response["output"]["message"]["content"]
        tool_input = next(
            (
                block["toolUse"].get("input")
                for block in blocks
                if "toolUse" in block and block["toolUse"].get("name") == tool_name
            ),
            None,
        )
        if tool_input is None:
            raise LLMOutputError(
                f"model returned no {tool_name!r} tool call (stopReason={stop_reason})"
            )
        if isinstance(tool_input, str):  # some models return the arguments as a JSON string
            try:
                tool_input = json.loads(tool_input)
            except json.JSONDecodeError as exc:
                raise LLMOutputError("tool input was not valid JSON") from exc
        try:
            value = output_model.model_validate(tool_input)
        except ValidationError as exc:
            raise LLMOutputError(
                f"tool input failed schema validation: {exc.error_count()} errors"
            ) from exc
        return StructuredResult(
            value=value,
            usage=_usage(response, elapsed_ms),
            stop_reason=stop_reason,
            model_id=model_id,
        )

    def embed(self, text: str, *, model_id: str, expected_dimensions: int) -> list[float]:
        if not text.strip():
            raise ValueError("cannot embed empty text")
        body = {"inputText": text, "dimensions": expected_dimensions, "normalize": True}
        response = call_with_retry(
            lambda: self._client.invoke_model(
                modelId=model_id,
                body=json.dumps(body),
                contentType="application/json",
                accept="application/json",
            ),
            self._retry,
        )
        payload = json.loads(response["body"].read())
        vector = payload.get("embedding")
        if not isinstance(vector, list) or len(vector) != expected_dimensions:
            got = len(vector) if isinstance(vector, list) else None
            raise LLMOutputError(f"expected a {expected_dimensions}-dimension embedding, got {got}")
        return [float(x) for x in vector]
