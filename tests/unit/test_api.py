import json
from pathlib import Path

from fastapi.responses import FileResponse
from fastapi.testclient import TestClient
from api import app, limiter
import pytest


client = TestClient(app)


def test_apihealth():
    response = client.get("/health")
    assert response.status_code == 200, "Status code not 200"
    assert response.json() == {"message": "API Healthy and Working"}


@pytest.fixture
def secrets_set(monkeypatch):
    """Known secrets, and a clean rate-limit count before and after each test."""
    monkeypatch.setenv("CHAT_API_SECRET", "right-secret")
    monkeypatch.setenv("FRONTEND_PASSWORD", "right-password")
    limiter.reset()
    yield
    limiter.reset()


CHAT_BODY = {"message": "hi", "reply_to": "123"}


def test_wrong_chat_secret_counts_toward_the_rate_limit(secrets_set):
    answers = [
        client.post(
            "/chat", json=CHAT_BODY, headers={"X-Chat-Secret": "wrong"}
        ).status_code
        for _ in range(11)
    ]
    assert answers == [401] * 10 + [429]


def test_wrong_page_password_counts_toward_the_rate_limit(secrets_set):
    answers = [
        client.get("/mnemosyne", auth=("john", "wrong")).status_code for _ in range(11)
    ]
    assert answers == [401] * 10 + [429]


def test_each_route_has_its_own_limit(secrets_set):
    for _ in range(10):
        client.get("/mnemosyne", auth=("john", "wrong"))
    assert client.get("/mnemosyne/app.js", auth=("john", "wrong")).status_code == 401


def test_secret_with_non_ascii_character_is_refused_without_crashing(secrets_set):
    # HTTP headers travel as latin-1 bytes: b"\xe9" is "é"
    response = client.post(
        "/chat", json=CHAT_BODY, headers={"X-Chat-Secret": b"wr\xe9ng"}
    )
    assert response.status_code == 401
    assert client.get("/mnemosyne", auth=("john", "wréng")).status_code == 401


def test_right_page_password_still_opens_the_widget(secrets_set):
    response = client.get("/mnemosyne", auth=("john", "right-password"))
    assert response.status_code == 200


PAGE_AUTH = ("john", "right-password")


def test_answer_streamed_in_pieces_reaches_the_widget_whole(secrets_set, monkeypatch):
    # 2026-12-28: the rate-limit middleware repeated the response headers on every piece,
    # the server dropped the connection on the 2nd one and the widget showed "Lookup failed"
    pieces = [
        {"type": "tool_use", "content": "search {'query': 'address'}"},
        {"type": "metadata", "content": {"input_tokens": 1}},
        {"type": "final_answer", "content": "the answer"},
    ]

    async def fake_agent(message, session_id):
        for piece in pieces:
            yield piece

    monkeypatch.setattr("api.send_message_to_ai", fake_agent)
    response = client.post(
        "/realtime/query", json={"message": "hi", "session_id": "1"}, auth=PAGE_AUTH
    )
    assert response.status_code == 200
    assert [json.loads(line) for line in response.text.splitlines()] == pieces
    # without it nginx holds every piece until the answer ends ("searching" shows up too late)
    assert response.headers["X-Accel-Buffering"] == "no"


@pytest.mark.parametrize(
    "route, file",
    [
        ("/mnemosyne", "mnemosyne/index.html"),
        ("/mnemosyne/app.js", "mnemosyne/app.js"),
    ],
)
def test_file_sent_in_pieces_arrives_whole(secrets_set, monkeypatch, route, file):
    # a file above chunk_size (64 KB; index.html has 60) also leaves in more than one piece
    monkeypatch.setattr(FileResponse, "chunk_size", 1024)
    response = client.get(route, auth=PAGE_AUTH)
    assert response.status_code == 200
    assert response.content == Path(file).read_bytes()


def test_wrong_password_on_the_voice_query_counts_toward_the_rate_limit(secrets_set):
    body = {"message": "hi", "session_id": "1"}
    answers = [
        client.post("/realtime/query", json=body, auth=("john", "wrong")).status_code
        for _ in range(11)
    ]
    assert answers == [401] * 10 + [429]
