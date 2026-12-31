"""Tests for visit_summaries.helpers.anthropic_client."""
import json
from unittest.mock import MagicMock

import pytest

from visit_summaries.helpers.llm_service import _build_client


def _client(model=""):
    client = _build_client(
        {"LLM_PROVIDER": "anthropic", "LLM_API_KEY": "key", "LLM_MODEL": model}
    )
    client.http = MagicMock()
    client.set_system_prompt(["Return JSON."])
    client.set_user_prompt(["Note data"])
    return client


def _reply(content, status=200):
    body = {"content": content, "usage": {"input_tokens": 11, "output_tokens": 7}}
    return MagicMock(status_code=status, text=json.dumps(body))


def test_request_body_suits_the_default_model():
    client = _client()
    client.http.post.return_value = _reply([{"type": "text", "text": "{}"}])
    client.request()
    body = json.loads(client.http.post.call_args.kwargs["data"])
    assert body["model"] == "claude-sonnet-5-5"
    assert "temperature" not in body
    assert body["output_config"] == {"effort": "low"}
    assert body["max_tokens"] == 8192


def test_effort_is_left_out_for_haiku_4_5():
    assert "output_config" not in _client("claude-haiku-4-5").to_dict()


def test_reply_text_is_read_past_a_thinking_block():
    client = _client()
    client.http.post.return_value = _reply(
        [{"type": "thinking", "thinking": ""}, {"type": "text", "text": '{"a": 1}'}]
    )
    response = client.request()
    assert response.response == '{"a": 1}'
    assert (response.tokens.prompt, response.tokens.generated) == (11, 7)


def test_reply_without_text_gives_an_empty_response():
    client = _client()
    client.http.post.return_value = _reply([])
    assert client.request().response == ""


@pytest.mark.parametrize("failure", ["status", "network"])
def test_failures_are_retried_and_keep_their_cause(failure):
    client = _client()
    if failure == "status":
        client.http.post.return_value = MagicMock(status_code=400, text="bad model")
    else:
        client.http.post.side_effect = ConnectionError("bad model")
    responses = client.attempt_requests(attempts=2)
    assert client.http.post.call_count == 2
    assert "bad model" in responses[0].response
