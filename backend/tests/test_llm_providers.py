"""Claude client, OpenAI embedder and the provider router, against stub SDK clients."""

from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from app.config import Settings
from app.llm.anthropic_client import FALLBACK_BETA, AnthropicClient
from app.llm.base import LLMText, LLMUnavailableError
from app.llm.openai_client import OpenAIClient
from app.llm.router import FallbackLLM
from app.services import build_services


class Answer(BaseModel):
    answer: str


def settings(**kw) -> Settings:
    base = dict(_env_file=None, gemini_api_key="", openai_api_key="", anthropic_api_key="")
    return Settings(**{**base, **kw})


def claude_message(text: str, stop_reason: str = "end_turn") -> SimpleNamespace:
    return SimpleNamespace(
        content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)],
        stop_reason=stop_reason,
    )


def claude_with(create) -> AnthropicClient:
    client = AnthropicClient(settings(anthropic_api_key="k", anthropic_effort="high"))
    client.client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create)))
    return client


def test_claude_request_shape_and_json():
    sent: list[dict] = []

    def create(**kwargs):
        sent.append(kwargs)
        return claude_message('{"answer": "42"}')

    out = claude_with(create).generate_json("question", Answer, system="sys", fast=True)

    kw = sent[0]
    assert out.data == Answer(answer="42") and out.model == "claude-opus-5-5"
    assert kw["system"] == "sys" and "temperature" not in kw
    assert kw["betas"] == [FALLBACK_BETA] and kw["fallbacks"] == "default"
    assert kw["output_config"] == {"effort": "low"}  # fast=True
    assert '"answer"' in kw["messages"][0]["content"]  # schema is in the prompt


def test_claude_uses_configured_effort_and_rejects_refusals():
    sent: list[dict] = []

    def create(**kwargs):
        sent.append(kwargs)
        return claude_message("", stop_reason="refusal")

    with pytest.raises(LLMUnavailableError, match="declined"):
        claude_with(create).generate_text("q")
    assert sent[0]["output_config"] == {"effort": "high"}


def test_claude_reads_images_but_not_audio():
    sent: list[dict] = []

    def create(**kwargs):
        sent.append(kwargs)
        return claude_message("Mitochondria are the powerhouse of the cell.")

    claude = claude_with(create)
    out = claude.read_media(b"\x89PNG", "image/png", "Transcribe the text.")

    content = sent[0]["messages"][0]["content"]
    assert out.text.startswith("Mitochondria")
    assert content[0]["type"] == "image" and content[0]["source"]["media_type"] == "image/png"
    assert content[1] == {"type": "text", "text": "Transcribe the text."}
    with pytest.raises(NotImplementedError):
        claude.read_media(b"", "audio/mp3", "Transcribe.")


def test_openai_transcribes_audio_but_not_images():
    sent: list[dict] = []

    def create(**kwargs):
        sent.append(kwargs)
        return SimpleNamespace(text="Hallo zusammen")

    client = OpenAIClient(settings(openai_api_key="k"))
    client.client = SimpleNamespace(audio=SimpleNamespace(transcriptions=SimpleNamespace(create=create)))

    assert client.read_media(b"ID3", "audio/mp3", "Transcribe.").text == "Hallo zusammen"
    assert sent[0]["model"] == "gpt-4o-transcribe" and sent[0]["file"][0] == "audio.mp3"
    with pytest.raises(NotImplementedError):
        client.read_media(b"", "image/png", "Read.")


class Stub:
    def __init__(self, name: str, fail: bool = False, media: bool = True) -> None:
        self.name, self.fail, self.media = name, fail, media

    @property
    def model_name(self) -> str:
        return self.name

    def generate_text(self, prompt, *, system=None, fast=False) -> LLMText:
        if self.fail:
            raise LLMUnavailableError(f"{self.name} has no credit")
        return LLMText(self.name, self.name)

    def read_media(self, data, mime_type, instruction) -> LLMText:
        if not self.media:
            raise NotImplementedError
        return LLMText(f"ocr by {self.name}", self.name)


def test_router_tries_providers_in_order():
    llm = FallbackLLM(Stub("claude", fail=True), None, Stub("openai"))
    assert llm.model_name == "claude"
    assert llm.generate_text("q").text == "openai"


def test_router_sends_ocr_to_the_first_provider_that_supports_it():
    llm = FallbackLLM(Stub("claude", media=False), Stub("gemini"))
    assert llm.read_media(b"", "image/png", "read").text == "ocr by gemini"
    with pytest.raises(NotImplementedError):
        FallbackLLM(Stub("claude", media=False)).read_media(b"", "image/png", "read")


def test_openai_embedder_requests_configured_dimensions_and_normalises():
    sent: list[dict] = []

    def create(**kwargs):
        sent.append(kwargs)
        return SimpleNamespace(data=[SimpleNamespace(embedding=[3.0, 4.0]) for _ in kwargs["input"]])

    client = OpenAIClient(settings(openai_api_key="k", embedding_dim=2))
    client.client = SimpleNamespace(embeddings=SimpleNamespace(create=create))

    assert client.embed_documents(["a", "b"]) == [[0.6, 0.8], [0.6, 0.8]]
    assert client.embed_query("q") == [0.6, 0.8]
    assert sent[0] == {"model": "text-embedding-3-small", "input": ["a", "b"], "dimensions": 2}


def test_services_put_claude_first_and_embed_with_openai(tmp_path):
    services = build_services(
        settings(
            anthropic_api_key="a",
            openai_api_key="o",
            llm_primary="anthropic",
            embedding_provider="openai",
            local_data_dir=str(tmp_path),
            chroma_path=str(tmp_path / "c"),
        )
    )
    assert [type(p).__name__ for p in services.llm.providers] == ["AnthropicClient", "OpenAIClient"]
    assert services.llm.model_name == "claude-opus-5-5"
    assert services.embedder.active_model == "text-embedding-3-small"
