"""Adapter over the Canvas SDK Anthropic client for current Claude models."""
from __future__ import annotations

import json
from http import HTTPStatus

from canvas_sdk.clients.llms import LlmAnthropic
from canvas_sdk.clients.llms.structures import LlmResponse, LlmTokens


class ClaudeClient(LlmAnthropic):
    """Anthropic client that works with models that think before answering.

    The SDK client always sends temperature, which current Claude models reject,
    and reads only the first content block, which is a thinking block when the
    model thinks first. This adapter corrects those two behaviors and nothing else.
    """

    def to_dict(self) -> dict:
        """Build the request body without temperature and with low effort."""
        payload: dict = super().to_dict()
        payload.pop("temperature", None)
        # The SDK stops every HTTP call after 30 seconds, and rephrasing extracted
        # data needs little reasoning. Haiku 4.5 does not accept the effort setting.
        if not self.settings.model.startswith("claude-haiku-4-5"):
            payload["output_config"] = {"effort": "low"}
        return payload

    def request(self) -> LlmResponse:
        """Call the Messages API and return the text blocks of the reply.

        Network errors are left to attempt_requests, which records and retries them.
        """
        reply = self.http.post(
            "/v1/messages",
            headers={
                "Content-Type": "application/json",
                "anthropic-version": "2023-06-01",
                "x-api-key": self.settings.api_key,
            },
            data=json.dumps(self.to_dict()),
        )
        if reply.status_code != HTTPStatus.OK.value:
            return LlmResponse(
                code=HTTPStatus(reply.status_code),
                response=reply.text,
                tokens=LlmTokens(prompt=0, generated=0),
            )

        body = json.loads(reply.text)
        text = "".join(
            block.get("text", "")
            for block in body.get("content", [])
            if block.get("type") == "text"
        )
        usage = body.get("usage", {})
        return LlmResponse(
            code=HTTPStatus.OK,
            response=text,
            tokens=LlmTokens(
                prompt=usage.get("input_tokens") or 0,
                generated=usage.get("output_tokens") or 0,
            ),
        )
