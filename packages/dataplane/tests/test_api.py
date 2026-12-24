"""The API without streaming."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from tallygate.core.openai.chat import MAX_MESSAGES, ChatCompletion
from tallygate.core.openai.embeddings import EmbeddingResponse
from tallygate.core.openai.models import ModelList
from tallygate.testing.golden import canonical, golden_files

from .conftest import KEY, PROVIDER_SECRET

if TYPE_CHECKING:
    import httpx2
    from pydantic import JsonValue
    from starlette.types import ASGIApp, Receive, Scope, Send

    from tallygate.testing.fake_provider.app import FakeProvider
    from tallygate.testing.server import Slot

CHAT = "/v1/chat/completions"


def chat(model: str = "chat", **more: JsonValue) -> dict[str, JsonValue]:
    messages: JsonValue = [{"role": "user", "content": "hello there"}]
    return {"model": model, "messages": messages, **more}


def error(response: httpx2.Response) -> dict[str, JsonValue]:
    """The error in a response, after checking that it has exactly OpenAI's shape."""
    body = response.json()
    assert response.headers["content-type"] == "application/json"
    assert set(body) == {"error"}
    assert set(body["error"]) == {"message", "type", "param", "code"}
    detail: dict[str, JsonValue] = body["error"]
    return detail


# What works


def test_a_chat_completion(client: httpx2.Client) -> None:
    response = client.post(CHAT, json=chat())
    assert response.status_code == 200
    answer = ChatCompletion.model_validate_json(response.content)
    assert answer.choices[0].message.content == "the quick brown fox jumps"
    assert answer.usage is not None
    assert answer.usage.completion_tokens == 5


def test_the_provider_gets_its_own_model_name_and_credential(
    client: httpx2.Client, provider: FakeProvider
) -> None:
    headers = {"authorization": f"Bearer {KEY.text}", "x-private": "1"}
    client.post(CHAT, json=chat(), headers=headers)
    received = provider.last_request
    assert received is not None
    assert received.body["model"] == "fake/tokens=5"
    # The provider's credential, never the caller's key.
    assert received.headers["authorization"] == f"Bearer {PROVIDER_SECRET}"
    assert "x-private" not in received.headers


@pytest.mark.parametrize(
    "file",
    [file for file in golden_files("openai").values() if file.model == "ChatCompletionRequest"],
    ids=lambda file: file.source[-40:],
)
def test_requests_from_the_api_reference_reach_the_provider(
    client: httpx2.Client, provider: FakeProvider, file: object
) -> None:
    """With everything in them, except that compatible servers do not know `developer`."""
    body = getattr(file, "body", None)
    assert isinstance(body, dict)
    sent = {**body, "model": "chat", "stream": False, "x_unknown": {"a": [1, 1.0]}}
    assert client.post(CHAT, json=sent).status_code == 200
    assert provider.last_request is not None
    expected = canonical({**sent, "model": "fake/tokens=5"})
    expected = expected.replace('"role":"developer"', '"role":"system"')
    assert canonical(provider.last_request.body) == expected


def test_answers_from_the_api_reference_reach_the_caller_unchanged(
    client: httpx2.Client, upstream: tuple[Slot, str]
) -> None:
    files = [file for file in golden_files("openai").values() if file.model == "ChatCompletion"]
    assert files
    for file in files:
        upstream[0].app = provider_that_says(json.dumps(file.body).encode())
        assert canonical(client.post(CHAT, json=chat()).content) == canonical(file.body)


def test_embeddings(client: httpx2.Client) -> None:
    request = {"model": "embed", "input": ["one", "two"], "dimensions": 4}
    answer = EmbeddingResponse.model_validate_json(
        client.post("/v1/embeddings", json=request).content
    )
    assert [len(item.embedding) for item in answer.data] == [4, 4]


def test_the_model_list_has_aliases_and_not_upstream_models(client: httpx2.Client) -> None:
    response = client.get("/v1/models")
    names = [model.id for model in ModelList.model_validate_json(response.content).data]
    assert {"chat", "embed"} <= set(names)
    assert "fake/" not in response.text


def test_a_large_request(client: httpx2.Client, provider: FakeProvider) -> None:
    """Large enough to be parsed in a thread."""
    messages: JsonValue = [{"role": "user", "content": "x" * 1000}] * 1000
    assert client.post(CHAT, json={**chat(), "messages": messages}).status_code == 200
    assert provider.last_request is not None
    assert provider.last_request.body["messages"] == messages


# What the caller did wrong


def test_a_bad_request_names_the_field(client: httpx2.Client, provider: FakeProvider) -> None:
    response = client.post(CHAT, json={"model": "chat", "messages": [{"role": "user"}]})
    assert response.status_code == 400
    assert error(response) == {
        "message": "Missing required parameter: 'messages[0].content'.",
        "type": "invalid_request_error",
        "param": "messages[0].content",
        "code": None,
    }
    assert provider.stats.requests == 0


@pytest.mark.parametrize(("messages", "param"), [(MAX_MESSAGES + 1, "messages"), (50_000, None)])
def test_too_many_messages(
    client: httpx2.Client, provider: FakeProvider, messages: int, param: str | None
) -> None:
    many: JsonValue = [{"role": "user", "content": ""}] * messages
    response = client.post(CHAT, json={**chat(), "messages": many})
    assert response.status_code == 400
    detail = error(response)
    assert (detail["type"], detail["param"]) == ("invalid_request_error", param)
    assert str(MAX_MESSAGES) in str(detail["message"])
    assert provider.stats.requests == 0


@pytest.mark.parametrize("path", [CHAT, "/v1/embeddings"])
def test_an_unknown_model(client: httpx2.Client, path: str) -> None:
    response = client.post(path, json={**chat("nope"), "input": "a"})
    assert response.status_code == 404
    assert (error(response)["code"], error(response)["param"]) == ("model_not_found", "model")


def test_a_model_that_cannot_do_this(client: httpx2.Client) -> None:
    for path, model in ((CHAT, "embed"), ("/v1/embeddings", "chat")):
        response = client.post(path, json={**chat(model), "input": "a"})
        assert response.status_code == 400
        assert error(response)["param"] == "model"


def test_a_body_that_is_too_large(client: httpx2.Client, provider: FakeProvider) -> None:
    body = b" " * (2 * 1024 * 1024 + 1)
    declared = client.post(CHAT, content=body)
    pieces = [body[start : start + 65536] for start in range(0, len(body), 65536)]
    streamed = client.post(CHAT, content=iter(pieces))
    for response in (declared, streamed):
        assert response.status_code == 413
        assert error(response)["code"] == "request_too_large"
    assert provider.stats.requests == 0


@pytest.mark.parametrize(
    ("method", "path", "status", "code"),
    [
        ("GET", "/", 404, "unknown_url"),
        ("POST", "/v1/completions", 404, "unknown_url"),
        ("GET", "/v1/models/", 404, "unknown_url"),
        ("GET", CHAT, 405, "method_not_allowed"),
    ],
)
def test_an_address_that_does_not_exist(
    client: httpx2.Client, method: str, path: str, status: int, code: str
) -> None:
    response = client.request(method, path)
    assert response.status_code == status
    assert error(response)["code"] == code
    assert response.headers.get("allow") == ("POST" if status == 405 else None)


# What the provider did wrong


@pytest.mark.parametrize(
    ("provider_status", "status", "code"),
    [
        (400, 400, "upstream_bad_request"),
        (401, 502, "upstream_auth_error"),
        (404, 502, "upstream_error"),
        (429, 429, "upstream_rate_limited"),
        (500, 502, "upstream_error"),
        (503, 503, "upstream_overloaded"),
    ],
)
def test_a_provider_that_fails(
    client: httpx2.Client, provider_status: int, status: int, code: str
) -> None:
    response = client.post(CHAT, json=chat(f"status-{provider_status}"))
    assert response.status_code == status
    assert error(response)["code"] == code
    # Only the caller's own mistakes are explained in the provider's words.
    assert ("told to fail" in str(error(response)["message"])) == (status == 400)
    waits = status in {429, 502, 503}
    assert response.headers.get("retry-after") == ("7" if waits else None)


def test_a_provider_that_does_not_answer(client: httpx2.Client) -> None:
    response = client.post(CHAT, json=chat("slow-headers"))
    assert response.status_code == 504
    assert error(response)["code"] == "upstream_timeout"


@pytest.mark.parametrize("path", [CHAT, "/v1/embeddings"])
@pytest.mark.parametrize(
    ("status", "content_type", "body", "expected"),
    [
        (200, "text/html", b"<html>", 502),
        (307, "application/json", b"{}", 502),
        (500, "text/plain", b"oops", 502),
        (400, "application/json", b"[]", 400),
        (400, "application/json", b'{"error": "text"}', 400),
        (400, "application/json", b'{"error": {"code": "context_length_exceeded"}}', 400),
    ],
)
def test_a_provider_that_makes_no_sense(
    client: httpx2.Client,
    upstream: tuple[Slot, str],
    path: str,
    status: int,
    content_type: str,
    body: bytes,
    expected: int,
) -> None:
    upstream[0].app = provider_that_says(body, status, content_type)
    model = "chat" if path == CHAT else "embed"
    response = client.post(path, json={**chat(model), "input": "a"})
    assert response.status_code == expected
    code = "context_length_exceeded" if b"context_length" in body else None
    assert code is None or error(response)["code"] == code


def test_an_answer_that_cannot_be_read_does_not_show_up_anywhere(
    client: httpx2.Client, upstream: tuple[Slot, str], caplog: pytest.LogCaptureFixture
) -> None:
    upstream[0].app = provider_that_says(b'{"id": "secret-answer", "choices": 5}')
    response = client.post(CHAT, json=chat())
    assert response.status_code == 502
    assert error(response)["code"] == "upstream_error"
    assert "'choices'" in caplog.text
    assert "secret-answer" not in response.text + caplog.text


def provider_that_says(
    body: bytes, status: int = 200, content_type: str = "application/json"
) -> ASGIApp:
    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        assert scope["type"] == "http"
        while (await receive()).get("more_body"):
            pass
        headers = [(b"content-type", content_type.encode())]
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    return app
