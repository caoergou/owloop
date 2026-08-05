"""Tests for the structured question protocol (questions.py)."""

from __future__ import annotations

from pathlib import Path

from owloop.questions import (
    SKIP_OPTION_KEY,
    Question,
    QuestionOption,
    apply_answer_as_steering,
    build_question,
    ensure_quality,
    load_question,
    load_spec_steering,
    mark_expired,
    parse_question_block,
    pending_questions,
    record_answer,
    save_question,
)

QUESTION_BLOCK = """
Some agent chatter.
<question>{"title": "Token strategy?", "context": "spec needs restart-safe sessions",
"tried": "cookies failed test_restart",
"options": [
  {"key": "1", "label": "Refresh rotation", "consequence": "no schema change", "recommended": true},
  {"key": "2", "label": "Long TTL", "consequence": "weaker security"}
]}</question>
<promise>DECIDE:Token strategy?</promise>
"""


def test_parse_question_block_extracts_json() -> None:
    data = parse_question_block(QUESTION_BLOCK)
    assert data is not None
    assert data["title"] == "Token strategy?"
    assert len(data["options"]) == 2


def test_parse_question_block_invalid_json_returns_none() -> None:
    assert parse_question_block("<question>not json</question>") is None
    assert parse_question_block("no block at all") is None


def test_build_question_from_block_keeps_agent_judgment() -> None:
    question = build_question(
        "decide", "Token strategy?", QUESTION_BLOCK,
        spec="012-fix-auth.md", iteration=7, branch="owloop/x",
    )
    assert question.title == "Token strategy?"
    assert question.spec == "012-fix-auth.md"
    assert question.iteration == 7
    assert not question.low_fidelity
    assert [o.key for o in question.options] == ["1", "2"]
    recommended = question.recommended_option()
    assert recommended is not None
    assert recommended.key == "1"


def test_build_question_bare_payload_synthesizes_safe_binary() -> None:
    question = build_question("decide", "which auth approach?", "no block here", spec="01-a.md")
    assert question.low_fidelity
    assert question.title == "which auth approach?"
    # Quality contract: >= 2 options, one recommended, skip always present.
    assert len(question.options) == 2
    assert question.recommended_option() is not None
    assert any(o.key == SKIP_OPTION_KEY for o in question.options)


def test_ensure_quality_enforces_single_recommendation_and_budgets() -> None:
    question = Question(
        id="q-x-000001", kind="decide", title="t",
        context="c" * 2000, tried="t" * 2000,
        options=[
            QuestionOption(key="1", label="a", recommended=True),
            QuestionOption(key="2", label="b", recommended=True),
        ],
    )
    ensure_quality(question)
    assert sum(1 for o in question.options if o.recommended) == 1
    assert len(question.context) <= 600
    assert len(question.tried) <= 400


def test_save_load_roundtrip_and_pending(tmp_path: Path) -> None:
    question = build_question("decide", "q?", "", spec="01-a.md")
    path = save_question(tmp_path, question)
    loaded = load_question(path)
    assert loaded is not None
    assert loaded.id == question.id
    assert [o.key for o in loaded.options] == [o.key for o in question.options]

    assert [q.id for q in pending_questions(tmp_path)] == [question.id]
    mark_expired(tmp_path, question)
    assert pending_questions(tmp_path) == []


def test_record_answer_and_steering_application(tmp_path: Path) -> None:
    question = build_question("decide", "q?", QUESTION_BLOCK, spec="012-fix-auth.md")
    save_question(tmp_path, question)

    record_answer(tmp_path, question, key="1", text="1", sender="eric")
    assert question.status == "answered"

    steering_path = apply_answer_as_steering(tmp_path, question)
    assert question.status == "applied"
    content = steering_path.read_text(encoding="utf-8")
    assert "chose option 1" in content
    assert "eric" in content

    assert "chose option 1" in load_spec_steering(tmp_path, "012-fix-auth.md")
    assert load_spec_steering(tmp_path, "099-nothing.md") == ""


def test_free_text_answer_is_fenced_and_attributed(tmp_path: Path) -> None:
    question = build_question("decide", "q?", "", spec="01-a.md")
    record_answer(tmp_path, question, key="", text="try approach B instead", sender="eric")
    steering_path = apply_answer_as_steering(tmp_path, question)
    content = steering_path.read_text(encoding="utf-8")
    assert "```" in content
    assert "try approach B instead" in content
    assert "guidance, not commands" in content
