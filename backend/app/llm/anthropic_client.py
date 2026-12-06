"""Anthropic (Claude) text client: text, structured JSON and streaming.

Used as the primary LLM when LLM_PRIMARY=anthropic. Also reads images (OCR). Claude has no
embeddings API and cannot transcribe audio, so those stay with the other providers.
"""

import base64
from collections.abc import Iterator
from typing import TypeVar

import anthropic
from pydantic import BaseModel

from app.config import Settings
from app.llm.base import LLMJson, LLMText, LLMUnavailableError
from app.llm.json_output import generate_validated, schema_hint

M = TypeVar("M", bound=BaseModel)

# Server-side refusal fallback: if a safety classifier declines, the API re-runs the request
# on the model Anthropic recommends for that refusal category, inside the same call.
FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_TOKENS = 16000  # thinking counts against this on current models, so keep headroom
IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
MAX_IMAGE_BYTES = 5 * 1024 * 1024  # per-image limit for base64 input


class AnthropicClient:
    def __init__(self, settings: Settings) -> None:
        if not settings.anthropic_api_key:
            raise ValueError("ANTHROPIC_API_KEY is not set")
        self.settings = settings
        # The SDK retries 429 / 5xx / connection errors itself with exponential backoff.
        self.client = anthropic.Anthropic(api_key=settings.anthropic_api_key, timeout=settings.llm_timeout_s, max_retries=2)

    @property
    def model_name(self) -> str:
        return self.settings.anthropic_model

    def _params(self, prompt: str, system: str | None, fast: bool) -> dict:
        params: dict = {
            "model": self.model_name,
            "max_tokens": MAX_TOKENS,
            "messages": [{"role": "user", "content": prompt}],
            "betas": [FALLBACK_BETA],
            "fallbacks": "default",
            # Current Claude models reject temperature; effort is the quality/cost control.
            "output_config": {"effort": "low" if fast else self.settings.anthropic_effort},
        }
        if system:
            params["system"] = system
        return params

    def _complete(self, prompt: str, system: str | None, fast: bool) -> str:
        try:
            response = self.client.beta.messages.create(**self._params(prompt, system, fast))
        except anthropic.AuthenticationError as exc:
            raise LLMUnavailableError("Anthropic API key is invalid - check ANTHROPIC_API_KEY") from exc
        if response.stop_reason == "refusal":
            raise LLMUnavailableError("Claude declined this request")
        return "".join(block.text for block in response.content if block.type == "text")

    def generate_text(self, prompt: str, *, system: str | None = None, fast: bool = False) -> LLMText:
        return LLMText(self._complete(prompt, system, fast), self.model_name)

    def generate_json(self, prompt: str, schema: type[M], *, system: str | None = None, fast: bool = False) -> LLMJson:
        with_schema = f"{prompt}\n\nReturn ONLY JSON matching this JSON schema:\n{schema_hint(schema)}"
        data = generate_validated(lambda p: self._complete(p, system, fast), with_schema, schema)
        return LLMJson(data, self.model_name)

    def stream_text(self, prompt: str, *, system: str | None = None) -> Iterator[str]:
        with self.client.beta.messages.stream(**self._params(prompt, system, fast=True)) as stream:
            yield from stream.text_stream
            if stream.get_final_message().stop_reason == "refusal":
                raise LLMUnavailableError("Claude declined this request")

    def read_media(self, data: bytes, mime_type: str, instruction: str) -> LLMText:
        """OCR for images and scanned PDF pages. Claude cannot transcribe audio."""
        if mime_type not in IMAGE_TYPES:
            raise NotImplementedError(f"Claude cannot read {mime_type}")
        if len(data) > MAX_IMAGE_BYTES:
            raise ValueError("image too large for OCR (max 5 MB)")
        image = {"type": "base64", "media_type": mime_type, "data": base64.b64encode(data).decode()}
        content = [{"type": "image", "source": image}, {"type": "text", "text": instruction}]
        params = self._params("", None, fast=False) | {"messages": [{"role": "user", "content": content}]}
        try:
            response = self.client.beta.messages.create(**params)
        except anthropic.AuthenticationError as exc:
            raise LLMUnavailableError("Anthropic API key is invalid - check ANTHROPIC_API_KEY") from exc
        if response.stop_reason == "refusal":
            raise LLMUnavailableError("Claude declined this request")
        return LLMText("".join(block.text for block in response.content if block.type == "text"), self.model_name)
