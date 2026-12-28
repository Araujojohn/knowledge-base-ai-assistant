import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

import tracing
from api import app, limiter

client = TestClient(app)
PAGE_AUTH = ("john", "right-password")
PIECES = [
    {"type": "tool_use", "content": "search {'query': 'projects'}"},
    {"type": "metadata", "content": {"input_tokens": 10, "output_tokens": 2}, "model": "m"},
    {"type": "final_answer", "content": "two projects"},
    {"type": "metadata", "content": {"input_tokens": 30, "output_tokens": 5}, "model": "m"},
]


@pytest.fixture
def sent(monkeypatch):
    """Everything recorded during the test, as (type, body)."""
    monkeypatch.setenv("CHAT_API_SECRET", "right-secret")
    monkeypatch.setenv("FRONTEND_PASSWORD", "right-password")
    limiter.reset()
    events = []
    monkeypatch.setattr(tracing, "record", lambda *new: events.extend(new))
    yield events
    limiter.reset()


def agent_that(answers, asked):
    async def fake_agent(message, session_id):
        asked.append(message)
        for piece in answers:
            if isinstance(piece, Exception):
                raise piece
            yield piece

    return fake_agent


def test_voice_lookup_carries_the_users_words_and_is_recorded(sent, monkeypatch):
    # 2026-12-28: "which projects do I have today?" reached the agent as "list the tasks due today"
    asked = []
    monkeypatch.setattr("api.send_message_to_ai", agent_that(PIECES, asked))
    body = {
        "message": "list the tasks due today",
        "session_id": "s1",
        "user_words": "which projects do I have today?",
        "turn_id": "t1",
    }
    response = client.post("/realtime/query", json=body, auth=PAGE_AUTH)

    assert [json.loads(line) for line in response.text.splitlines()] == PIECES
    assert "The user's exact words: which projects do I have today?" in asked[0]
    kinds = [kind for kind, _ in sent]
    assert kinds == ["trace-create", "span-create", "generation-create", "generation-create"]
    trace, lookup, first_call, _ = [recorded for _, recorded in sent]
    assert (trace["id"], trace["sessionId"], trace["input"]) == ("t1", "s1", "which projects do I have today?")
    assert lookup["output"] == "two projects" and "level" not in lookup
    assert first_call["output"] == ["search {'query': 'projects'}"]
    assert first_call["usageDetails"] == {"input": 10, "output": 2}


def test_request_from_a_page_without_the_users_words_still_works(sent, monkeypatch):
    asked = []
    monkeypatch.setattr("api.send_message_to_ai", agent_that(PIECES, asked))
    client.post("/realtime/query", json={"message": "hi", "session_id": "s1"}, auth=PAGE_AUTH)
    assert asked == ["hi"]


def test_agent_that_breaks_midway_is_recorded_as_an_error(sent, monkeypatch):
    monkeypatch.setattr("api.send_message_to_ai", agent_that([PIECES[0], RuntimeError("down")], []))
    with pytest.raises(RuntimeError):
        client.post("/realtime/query", json={"message": "hi", "session_id": "s1"}, auth=PAGE_AUTH)
    assert sent[1][1]["level"] == "ERROR"


def test_whatsapp_message_is_recorded(sent, monkeypatch):
    async def no_send(message, number):
        pass

    monkeypatch.setattr("api.send_message_to_ai", agent_that(PIECES, []))
    monkeypatch.setattr("api.whatsapp.send_to_whatsapp", no_send)
    response = client.post(
        "/chat", json={"message": "hi", "reply_to": "123"}, headers={"X-Chat-Secret": "right-secret"}
    )
    assert response.status_code == 200
    assert (sent[0][1]["name"], sent[0][1]["input"]) == ("whatsapp", "hi")


def test_spoken_turn_is_recorded_and_needs_the_password(sent):
    turn = {"session_id": "s1", "turn_id": "t1", "user": "hi", "assistant": "hello"}
    assert client.post("/realtime/turn", json=turn).status_code == 401
    assert sent == []
    assert client.post("/realtime/turn", json=turn, auth=PAGE_AUTH).status_code == 204
    assert (sent[0][1]["input"], sent[0][1]["output"]) == ("hi", "hello")

    client.post("/realtime/turn", json={**turn, "assistant": "", "error": "no credits"}, auth=PAGE_AUTH)
    assert sent[-1][1]["statusMessage"] == "no credits"


@pytest.mark.parametrize("route", ["/mnemosyne", "/mnemosyne/app.js"])
def test_browser_never_reuses_an_old_page_without_asking(sent, route):
    # 2026-12-28: the new page ran with a cached script from two months before; its buttons did nothing
    assert client.get(route, auth=PAGE_AUTH).headers["Cache-Control"] == "no-cache"


def test_langfuse_down_or_refusing_never_breaks_the_answer(monkeypatch, caplog):
    for name in ("LANGFUSE_HOST", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
        monkeypatch.setenv(name, "http://langfuse")
    answers = [httpx.ConnectError("down"), httpx.Response(207, json={"errors": [{"status": 400}]})]

    async def fake_post(self, url, **kwargs):
        # Langfuse refuses any event whose body has no id
        assert all(event["body"]["id"] for event in kwargs["json"]["batch"])
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        answer.request = httpx.Request("POST", url)
        return answer

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

    async def two_records():
        for _ in range(2):
            tracing.record(("trace-create", {"id": "t"}), ("generation-create", {"traceId": "t"}))
            await asyncio.gather(*tracing._sending)

    asyncio.run(two_records())
    assert answers == []
    assert caplog.text.count("conversation not recorded in Langfuse") == 2
