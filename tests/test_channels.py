"""Tests for answer channels: rendering, correlation, and Telegram transport."""

from __future__ import annotations

import json
from typing import Any

import pytest

from owloop.channels import (
    NtfyChannel,
    Reply,
    TelegramChannel,
    channels_from_env,
    is_night,
    match_reply,
    render_question,
)
from owloop.questions import SKIP_OPTION_KEY, Question, build_question

QUESTION_BLOCK = """
<question>{"title": "Token strategy?", "context": "needs restart-safe sessions",
"options": [
  {"key": "1", "label": "Refresh rotation", "consequence": "no schema change", "recommended": true},
  {"key": "2", "label": "Long TTL", "consequence": "weaker security"}
]}</question>
"""


def _question(spec: str = "012-fix-auth.md") -> Question:
    return build_question("decide", "Token strategy?", QUESTION_BLOCK, spec=spec, iteration=7)


# ---- night window -----------------------------------------------------------

@pytest.mark.parametrize(
    ("hour", "expected"),
    [(23, True), (2, True), (7, True), (8, False), (12, False), (21, False), (22, True)],
)
def test_is_night_wraps_midnight(hour: int, expected: bool) -> None:
    assert is_night(hour, (22, 8)) is expected


def test_is_night_degenerate_window_is_never_night() -> None:
    assert is_night(3, (8, 8)) is False


# ---- rendering --------------------------------------------------------------

def test_render_night_is_recommendation_first_binary() -> None:
    text, buttons = render_question(_question(), night=True)
    assert "I recommend: Refresh rotation" in text
    assert "nothing merges tonight" in text
    # Binary: approve or skip, nothing else.
    assert [key for key, _ in buttons] == ["1", SKIP_OPTION_KEY]
    # The multi-way tradeoff never crosses the channel at night.
    assert "Long TTL" not in text


def test_render_day_lists_all_options_with_consequences() -> None:
    text, buttons = render_question(_question(), night=False)
    assert "1) Refresh rotation ← recommended" in text
    assert "2) Long TTL" in text
    assert "weaker security" in text
    assert "⏰" in text
    assert [key for key, _ in buttons] == ["1", "2"]


def test_render_day_truncates_context_never_options() -> None:
    question = _question()
    question.context = "x" * 600
    question.tried = "y" * 400
    for option in question.options:
        option.consequence = option.consequence * 40
    text, _ = render_question(question, night=False)
    assert len(text) <= 4096
    for option in question.options:
        assert option.consequence in text  # options are the decision — kept whole


# ---- reply correlation ------------------------------------------------------

def test_match_reply_button_callback_is_explicit() -> None:
    question = _question()
    reply = Reply(sender="eric", text="q:...", question_id=question.id, option_key="1")
    matched, key = match_reply(reply, [question])
    assert matched is question
    assert key == "1"


def test_match_reply_id_in_text() -> None:
    question = _question()
    matched, key = match_reply(Reply(sender="e", text=f"{question.id} 2"), [question])
    assert matched is question
    assert key == "2"


def test_match_reply_bare_key_only_when_single_pending() -> None:
    q1, q2 = _question(), _question("013-other.md")
    matched, key = match_reply(Reply(sender="e", text="1"), [q1])
    assert matched is not None
    assert matched.id == q1.id
    assert key == "1"
    # Ambiguous with two pending: never guess.
    ambiguous, _ = match_reply(Reply(sender="e", text="1"), [q1, q2])
    assert ambiguous is None


def test_match_reply_skip_and_steer_verbs() -> None:
    question = _question()
    matched, key = match_reply(Reply(sender="e", text="/skip"), [question])
    assert matched is not None
    assert matched.id == question.id
    assert key == SKIP_OPTION_KEY
    matched, key = match_reply(Reply(sender="e", text="/steer use approach B"), [question])
    assert matched is not None
    assert matched.id == question.id
    assert key == "/steer"


def test_match_reply_unknown_id_matches_nothing() -> None:
    matched, _ = match_reply(Reply(sender="e", text="hello", question_id="q-nope-000000"), [_question()])
    assert matched is None


# ---- Telegram transport (urllib mocked) --------------------------------------

class _FakeResponse:
    def __init__(self, body: bytes):
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class _FakeHTTP:
    """Patches urllib.request.urlopen; scripts responses and records calls."""

    def __init__(self, responses: list[dict[str, Any]]):
        self.responses = responses
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, request: Any, timeout: float = 0) -> _FakeResponse:
        payload = json.loads(request.data.decode("utf-8")) if request.data else {}
        self.calls.append((request.full_url, payload))
        return _FakeResponse(json.dumps(self.responses.pop(0)).encode("utf-8"))


def test_telegram_post_question_sends_buttons_and_tracks_message(monkeypatch) -> None:
    fake = _FakeHTTP([{"ok": True, "result": {"message_id": 42}}])
    monkeypatch.setattr("urllib.request.urlopen", fake)
    channel = TelegramChannel("tok", "111")
    question = _question()
    text, buttons = render_question(question, night=True)

    assert channel.post_question(question, text, buttons) is True
    url, payload = fake.calls[0]
    assert "bottok/sendMessage" in url
    assert payload["chat_id"] == "111"
    callback_data = payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    assert callback_data == f"q:{question.id}:1"
    assert len(callback_data.encode()) <= 64  # Telegram hard limit
    assert channel._question_messages[question.id] == 42


def test_telegram_poll_parses_callback_and_drops_foreign_chats(monkeypatch) -> None:
    question = _question()
    updates = {
        "ok": True,
        "result": [
            {  # allowlisted button press
                "update_id": 7,
                "callback_query": {
                    "id": "cb1",
                    "from": {"username": "eric"},
                    "message": {"chat": {"id": 111}},
                    "data": f"q:{question.id}:1",
                },
            },
            {  # foreign chat: silently dropped
                "update_id": 8,
                "message": {"chat": {"id": 999}, "text": "1", "from": {"username": "mallory"}},
            },
            {  # allowlisted text reply
                "update_id": 9,
                "message": {"chat": {"id": 111}, "text": "/skip", "from": {"username": "eric"}},
            },
        ],
    }
    fake = _FakeHTTP([updates, {"ok": True, "result": True}])
    monkeypatch.setattr("urllib.request.urlopen", fake)
    channel = TelegramChannel("tok", "111")

    replies = channel.poll_replies(timeout=1)
    assert len(replies) == 2
    assert replies[0].question_id == question.id
    assert replies[0].option_key == "1"
    assert replies[1].text == "/skip"
    assert channel._offset == 10  # next poll starts after the last update


def test_telegram_transport_error_returns_empty_never_raises(monkeypatch) -> None:
    def _boom(request, timeout=0):
        raise OSError("network down")

    monkeypatch.setattr("urllib.request.urlopen", _boom)
    channel = TelegramChannel("tok", "111")
    assert channel.notify("hi") is False
    assert channel.poll_replies(timeout=1) == []
    assert channel.last_error


def test_ntfy_notify_posts_to_topic(monkeypatch) -> None:
    seen: dict[str, Any] = {}

    def _capture(request: Any, timeout: float = 0) -> _FakeResponse:
        seen["url"] = request.full_url
        seen["body"] = request.data
        return _FakeResponse(b"{}")

    monkeypatch.setattr("urllib.request.urlopen", _capture)
    channel = NtfyChannel("owl-topic")
    assert channel.notify("night report") is True
    assert seen["url"] == "https://ntfy.sh/owl-topic"
    assert seen["body"] == b"night report"
    assert channel.bidirectional is False


# ---- factory -----------------------------------------------------------------

def test_channels_from_env_builds_and_validates() -> None:
    env = {
        "OWLOOP_TELEGRAM_BOT_TOKEN": "t",
        "OWLOOP_TELEGRAM_CHAT_ID": "1",
        "OWLOOP_NTFY_TOPIC": "topic",
    }
    channels = channels_from_env(["telegram", "ntfy"], env)
    assert [c.name for c in channels] == ["telegram", "ntfy"]

    with pytest.raises(ValueError, match="OWLOOP_TELEGRAM_BOT_TOKEN"):
        channels_from_env(["telegram"], {})
    with pytest.raises(ValueError, match="unknown channel"):
        channels_from_env(["carrier-pigeon"], env)
