import pytest
from fastapi.testclient import TestClient

from api import create_api_app
from core.reasoning_translation import TranslationError, validate_parts


def test_translation_auth_input_scope_and_separate_usage(api_runtime):
    calls = []

    async def translate(texts):
        calls.append(texts)
        return ["三角形。"]

    client = TestClient(create_api_app(api_runtime, reasoning_translator=translate))
    url = "/api/reasoning/translate"
    data = {"texts": ["The triangle."]}
    assert client.post(url, json=data).status_code == 401
    assert client.post("/api/login", json={"username": "alice", "password": "pw-alice-1"}).status_code == 200
    assert client.post(url, headers={"Origin": "https://another.example"}, json=data).status_code == 403
    assert client.post(url, json={"texts": [" "]}).status_code == 400
    assert client.post(url, json={"texts": [1]}).status_code == 422
    assert calls == []
    before = api_runtime.daily_usage_store.path.read_bytes() if api_runtime.daily_usage_store.path.exists() else None
    assert client.post(url, json=data).json() == {"translations": ["三角形。"]}
    assert calls == [data["texts"]]
    after = api_runtime.daily_usage_store.path.read_bytes() if api_runtime.daily_usage_store.path.exists() else None
    assert before == after


def test_translation_failure_is_recoverable(api_runtime):
    async def translate(texts):
        raise TranslationError("Bing 翻译超时，请重试。")

    client = TestClient(create_api_app(api_runtime, reasoning_translator=translate))
    client.post("/api/login", json={"username": "alice", "password": "pw-alice-1"}).raise_for_status()
    response = client.post("/api/reasoning/translate", json={"texts": ["The triangle."]})
    assert response.status_code == 502
    assert response.json() == {"detail": "Bing 翻译超时，请重试。"}


@pytest.mark.parametrize(("text", "valid"), [("a" * 2000, True), ("😀" * 1001, False), ("\ud800", False)])
def test_utf16_limit(text, valid):
    assert validate_parts([text]) is valid
