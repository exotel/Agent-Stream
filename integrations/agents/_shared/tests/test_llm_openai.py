"""Offline tests for llm_openai: no network and no keys are used."""

import asyncio
import json

import httpx
import pytest

from integrations.agents._shared import providers

OPENAI_ENV = (
    "OPENAI_API_KEY",
    "OPENAI_MODEL",
    "SYSTEM_PROMPT",
    "AZURE_OPENAI_ENDPOINT",
    "AZURE_OPENAI_API_KEY",
    "AZURE_OPENAI_DEPLOYMENT",
)
REPLY = {"choices": [{"message": {"content": "hello"}}]}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in OPENAI_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def sent(monkeypatch):
    requests = []
    real_client = httpx.AsyncClient

    def reply(request):
        requests.append(request)
        return httpx.Response(200, json=REPLY)

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(reply), **kwargs),
    )
    return requests


def test_openai_path(sent, monkeypatch):
    """Without an Azure endpoint the request goes to OpenAI, as before."""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fake")

    assert asyncio.run(providers.llm_openai("hi")) == "hello"

    (request,) = sent
    assert str(request.url) == "https://api.openai.com/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer sk-fake"
    assert "api-key" not in request.headers
    assert json.loads(request.content)["model"] == "gpt-4.1-mini"


def test_azure_path(sent, monkeypatch):
    """AZURE_OPENAI_ENDPOINT switches to the Azure OpenAI v1 API with the api-key header."""
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://my-res.openai.azure.com/")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "az-fake")
    monkeypatch.setenv("AZURE_OPENAI_DEPLOYMENT", "my-gpt-deployment")

    assert asyncio.run(providers.llm_openai("hi")) == "hello"

    (request,) = sent
    assert str(request.url) == "https://my-res.openai.azure.com/openai/v1/chat/completions"
    assert "api-version" not in request.url.params
    assert request.headers["api-key"] == "az-fake"
    assert "authorization" not in request.headers
    assert json.loads(request.content)["model"] == "my-gpt-deployment"


def test_blank_env_uses_defaults(sent, monkeypatch):
    """Blank values, as `cp .env.example .env` leaves them, fall back to defaults."""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fake")
    for name in ("OPENAI_MODEL", "SYSTEM_PROMPT", "AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_DEPLOYMENT"):
        monkeypatch.setenv(name, "")

    asyncio.run(providers.llm_openai("hi"))

    (request,) = sent
    assert request.url.host == "api.openai.com"
    body = json.loads(request.content)
    assert body["model"] == "gpt-4.1-mini"
    assert body["messages"][0]["content"] == "You are a concise helpful phone assistant."
