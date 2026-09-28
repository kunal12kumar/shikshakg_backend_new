"""BedrockClient against botocore's Stubber: request shapes are validated against the real
bedrock-runtime service model, with no network calls."""

import io
import json
from collections.abc import Iterator
from typing import Any, Literal

import boto3
import pytest
from botocore.response import StreamingBody
from botocore.stub import ANY, Stubber
from pydantic import BaseModel

from app.platform.llm.bedrock import BedrockClient, LLMOutputError, _inline_refs
from tests.conftest import make_settings

MODEL = "apac.amazon.nova-pro-v1:0"
EMBED_MODEL = "amazon.titan-embed-text-v2:0"


class Option(BaseModel):
    label: Literal["A", "B", "C", "D"]
    text: str


class GeneratedMCQ(BaseModel):
    question: str
    options: list[Option]
    answer: Literal["A", "B", "C", "D"]


@pytest.fixture
def runtime() -> Iterator[tuple[BedrockClient, Stubber]]:
    raw = boto3.client(
        "bedrock-runtime",
        region_name="ap-south-1",
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
    )
    with Stubber(raw) as stubber:
        yield BedrockClient(make_settings(), client=raw), stubber
        stubber.assert_no_pending_responses()


def _converse_response(
    content: list[dict[str, Any]], stop_reason: str = "tool_use"
) -> dict[str, Any]:
    return {
        "output": {"message": {"role": "assistant", "content": content}},
        "stopReason": stop_reason,
        "usage": {"inputTokens": 120, "outputTokens": 80, "totalTokens": 200},
        "metrics": {"latencyMs": 640},
    }


VALID_MCQ = {
    "question": "Which city was the capital of the Mauryan Empire?",
    "options": [
        {"label": "A", "text": "Taxila"},
        {"label": "B", "text": "Ujjain"},
        {"label": "C", "text": "Mathura"},
        {"label": "D", "text": "Pataliputra"},
    ],
    "answer": "D",
}


def test_structured_output_is_forced_through_a_tool_and_validated(
    runtime: tuple[BedrockClient, Stubber],
) -> None:
    client, stubber = runtime
    stubber.add_response(
        "converse",
        _converse_response(
            [{"toolUse": {"toolUseId": "t1", "name": "record_output", "input": VALID_MCQ}}]
        ),
        expected_params={
            "modelId": MODEL,
            "system": [{"text": "You write exam questions."}, {"cachePoint": {"type": "default"}}],
            "messages": ANY,
            "inferenceConfig": ANY,
            "toolConfig": {
                "tools": [
                    {
                        "toolSpec": {
                            "name": "record_output",
                            "description": ANY,
                            "inputSchema": {"json": ANY},
                        }
                    }
                ],
                "toolChoice": {"tool": {"name": "record_output"}},
            },
        },
    )
    result = client.converse_structured(
        model_id=MODEL,
        system="You write exam questions.",
        user_text="One question on the Mauryan Empire.",
        output_model=GeneratedMCQ,
        cache_system=True,
    )
    assert result.value.answer == "D"
    assert result.usage.input_tokens == 120
    assert result.usage.latency_ms == 640
    assert result.stop_reason == "tool_use"


def test_greedy_decoding_sends_nova_top_k(runtime: tuple[BedrockClient, Stubber]) -> None:
    client, stubber = runtime
    stubber.add_response(
        "converse",
        _converse_response(
            [{"toolUse": {"toolUseId": "t1", "name": "record_output", "input": VALID_MCQ}}]
        ),
        expected_params={
            "modelId": MODEL,
            "system": ANY,
            "messages": ANY,
            "inferenceConfig": {"maxTokens": 4096, "temperature": 0.0},
            "toolConfig": ANY,
            "additionalModelRequestFields": {"inferenceConfig": {"topK": 1}},
        },
    )
    result = client.converse_structured(
        model_id=MODEL,
        system="s",
        user_text="u",
        output_model=GeneratedMCQ,
        temperature=0.0,
        top_k=1,
    )
    assert result.value.answer == "D"


def test_missing_tool_call_is_an_output_error(runtime: tuple[BedrockClient, Stubber]) -> None:
    client, stubber = runtime
    stubber.add_response(
        "converse", _converse_response([{"text": "Sure! Here it is..."}], "end_turn")
    )
    with pytest.raises(LLMOutputError, match="no 'record_output' tool call"):
        client.converse_structured(
            model_id=MODEL, system="s", user_text="u", output_model=GeneratedMCQ
        )


def test_schema_violations_are_rejected(runtime: tuple[BedrockClient, Stubber]) -> None:
    client, stubber = runtime
    invalid = {**VALID_MCQ, "answer": "E"}
    stubber.add_response(
        "converse",
        _converse_response(
            [{"toolUse": {"toolUseId": "t1", "name": "record_output", "input": invalid}}]
        ),
    )
    with pytest.raises(LLMOutputError, match="schema validation"):
        client.converse_structured(
            model_id=MODEL, system="s", user_text="u", output_model=GeneratedMCQ
        )


def test_tool_schema_is_self_contained() -> None:
    schema = _inline_refs(GeneratedMCQ.model_json_schema())
    rendered = json.dumps(schema)
    assert "$ref" not in rendered
    assert "$defs" not in rendered
    assert schema["properties"]["options"]["items"]["properties"]["label"]["enum"] == [
        "A",
        "B",
        "C",
        "D",
    ]


def _embedding_body(vector: list[float]) -> StreamingBody:
    raw = json.dumps({"embedding": vector, "inputTextTokenCount": 9}).encode()
    return StreamingBody(io.BytesIO(raw), len(raw))


def test_embed_returns_the_expected_dimensions(runtime: tuple[BedrockClient, Stubber]) -> None:
    client, stubber = runtime
    stubber.add_response(
        "invoke_model",
        {"body": _embedding_body([0.01] * 1024), "contentType": "application/json"},
        expected_params={
            "modelId": EMBED_MODEL,
            "body": json.dumps(
                {"inputText": "Mauryan capital", "dimensions": 1024, "normalize": True}
            ),
            "contentType": "application/json",
            "accept": "application/json",
        },
    )
    vector = client.embed("Mauryan capital", model_id=EMBED_MODEL, expected_dimensions=1024)
    assert len(vector) == 1024


def test_embed_rejects_wrong_dimensions(runtime: tuple[BedrockClient, Stubber]) -> None:
    client, stubber = runtime
    stubber.add_response(
        "invoke_model", {"body": _embedding_body([0.01] * 512), "contentType": "application/json"}
    )
    with pytest.raises(LLMOutputError, match="1024-dimension"):
        client.embed("text", model_id=EMBED_MODEL, expected_dimensions=1024)


def test_embed_refuses_empty_text(runtime: tuple[BedrockClient, Stubber]) -> None:
    client, _ = runtime
    with pytest.raises(ValueError, match="empty"):
        client.embed("   ", model_id=EMBED_MODEL, expected_dimensions=1024)
