"""Engine integration tests for answer channels (issue #53, Layer 6)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from owloop.adapters import AgentResult, MockAdapter
from owloop.channels import AnswerChannel, Reply
from owloop.engine import EngineConfig, OwloopEngine


def _git_init(repo: Path) -> None:
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("# test", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo, check=True, capture_output=True)


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git_init(repo)
    (repo / ".owloop" / "specs").mkdir(parents=True)
    (repo / ".owloop" / "specs" / "01-test.md").write_text("# spec", encoding="utf-8")
    return repo


class FakeChannel(AnswerChannel):
    """Scripted channel: instant polls, records everything, no network."""

    name = "fake"

    def __init__(self, replies: list[Reply] | None = None, bidirectional: bool = True):
        self.bidirectional = bidirectional
        self._replies = list(replies or [])
        self.notifications: list[str] = []
        self.posted: list[tuple[str, str, list]] = []
        self.acks: list[tuple[str, str]] = []

    def notify(self, text: str) -> bool:
        self.notifications.append(text)
        return True

    def post_question(self, question, text, buttons) -> bool:
        self.posted.append((question.id, text, buttons))
        return True

    def poll_replies(self, timeout: float) -> list[Reply]:
        return [self._replies.pop(0)] if self._replies else []

    def ack(self, question, text: str) -> None:
        self.acks.append((question.id, text))


DECIDE_STDOUT = (
    '<question>{"title": "Which token strategy?", "context": "restart-safe sessions needed",'
    ' "options": ['
    '{"key": "1", "label": "Refresh rotation", "consequence": "no schema change", "recommended": true},'
    '{"key": "2", "label": "Long TTL", "consequence": "weaker security"}]}</question>\n'
    "<promise>DECIDE:Which token strategy?</promise>"
)

DECIDE_RESULT = AgentResult(
    stdout=DECIDE_STDOUT, returncode=0, success=True, has_completion_signal=False,
)
DONE_RESULT = AgentResult(
    stdout="done\n<promise>DONE</promise>", returncode=0, success=True,
    has_completion_signal=True, done_signal="<promise>DONE</promise>",
)


def test_decide_without_channels_stops_as_before(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    adapter = MockAdapter(responses=[DECIDE_RESULT])
    engine = OwloopEngine(EngineConfig(project_dir=repo, worktree=False, max_iterations=3), adapter)

    summary = engine.run()

    assert summary.stopped_reason == "decide"
    assert summary.decision_question == "Which token strategy?"
    # The question is still persisted for the morning, even with no channel.
    question_files = list((repo / ".owloop" / "questions").glob("q-*.json"))
    assert len(question_files) == 1
    data = json.loads(question_files[0].read_text(encoding="utf-8"))
    assert data["status"] == "expired"
    assert data["title"] == "Which token strategy?"


def test_decide_answered_via_channel_continues_loop_with_steering(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    channel = FakeChannel(replies=[Reply(sender="eric", text="1")])
    adapter = MockAdapter(responses=[DECIDE_RESULT, DONE_RESULT])
    engine = OwloopEngine(
        EngineConfig(project_dir=repo, worktree=False, max_iterations=2, channels=[channel]),
        adapter,
    )

    summary = engine.run()

    # The answer un-wedged the run: it did NOT stop on decide.
    assert summary.stopped_reason == "max_iterations"
    assert summary.iterations == 2

    # Question posted, answered, acked, applied.
    assert len(channel.posted) == 1
    assert channel.acks and "answered by eric" in channel.acks[0][1]
    question_file = next((repo / ".owloop" / "questions").glob("q-*.json"))
    assert json.loads(question_file.read_text(encoding="utf-8"))["status"] == "applied"

    # The next iteration's prompt carries the decision as steering.
    second_prompt = adapter.calls[1][0]
    assert "chose option 1" in second_prompt
    assert "Follow these decisions instead of asking again" in second_prompt


def test_decide_skip_reply_stops_run_gracefully(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    channel = FakeChannel(replies=[Reply(sender="eric", text="/skip")])
    adapter = MockAdapter(responses=[DECIDE_RESULT])
    engine = OwloopEngine(
        EngineConfig(project_dir=repo, worktree=False, max_iterations=3, channels=[channel]),
        adapter,
    )

    summary = engine.run()

    assert summary.stopped_reason == "decide"
    question_file = next((repo / ".owloop" / "questions").glob("q-*.json"))
    data = json.loads(question_file.read_text(encoding="utf-8"))
    assert data["answer_key"] == "skip"
    assert data["answered_by"] == "eric"


def test_decide_expired_with_zero_wait_stops(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    channel = FakeChannel()  # bidirectional but silent
    adapter = MockAdapter(responses=[DECIDE_RESULT])
    engine = OwloopEngine(
        EngineConfig(
            project_dir=repo, worktree=False, max_iterations=3,
            channels=[channel], question_wait_minutes=0,
        ),
        adapter,
    )

    summary = engine.run()

    assert summary.stopped_reason == "decide"
    question_file = next((repo / ".owloop" / "questions").glob("q-*.json"))
    assert json.loads(question_file.read_text(encoding="utf-8"))["status"] == "expired"


def test_blocked_notifies_channels_and_stops(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    channel = FakeChannel(bidirectional=False)
    adapter = MockAdapter(
        responses=[
            AgentResult(
                stdout="<promise>BLOCKED:missing API key</promise>",
                returncode=0, success=True, has_completion_signal=False,
            )
        ]
    )
    engine = OwloopEngine(
        EngineConfig(project_dir=repo, worktree=False, max_iterations=3, channels=[channel]),
        adapter,
    )

    summary = engine.run()

    assert summary.stopped_reason == "blocked"
    assert any("blocked" in n and "missing API key" in n for n in channel.notifications)


def test_run_complete_sends_summary_notification(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    channel = FakeChannel(bidirectional=False)
    adapter = MockAdapter(responses=[DONE_RESULT])
    engine = OwloopEngine(
        EngineConfig(project_dir=repo, worktree=False, max_iterations=1, channels=[channel]),
        adapter,
    )

    engine.run()

    assert any("run finished" in n for n in channel.notifications)


def test_channel_transport_failure_never_stops_the_loop(tmp_path: Path) -> None:
    class ExplodingChannel(AnswerChannel):
        name = "exploding"
        bidirectional = True

        def notify(self, text: str) -> bool:
            raise OSError("boom")

        def post_question(self, question, text, buttons) -> bool:
            raise OSError("boom")

        def poll_replies(self, timeout: float) -> list[Reply]:
            raise OSError("boom")

        def ack(self, question, text: str) -> None:
            raise OSError("boom")

    repo = _make_repo(tmp_path)
    adapter = MockAdapter(responses=[DONE_RESULT])
    engine = OwloopEngine(
        EngineConfig(
            project_dir=repo, worktree=False, max_iterations=1,
            channels=[ExplodingChannel()], question_wait_minutes=0,
        ),
        adapter,
    )
    events: list[str] = []
    engine.on_event = lambda kind, data: events.append(kind)

    summary = engine.run()

    assert summary.stopped_reason == "max_iterations"
    assert "channel_error" in events
