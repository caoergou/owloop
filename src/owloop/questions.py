"""Structured question protocol for human-in-the-loop decisions.

When an iteration ends with ``<promise>DECIDE:...</promise>`` (or hits a
blocker), the agent may precede the promise with a structured block:

    <question>{"title": "...", "context": "...", "options": [...]}</question>

The engine enriches that block with mechanical facts it owns (spec name,
iteration, branch) and enforces a quality contract before anything reaches a
notification channel: at least two options, exactly one recommendation, and a
mandatory no-answer default. Bare ``DECIDE:text`` payloads without a block are
synthesized into a low-fidelity question so old-format agents keep working.

Questions are persisted as JSON under ``.owloop/questions/`` — the file is the
source of truth; channel delivery is best-effort transport on top of it.
Answers are applied as per-spec steering under ``.owloop/steering/`` which the
next iteration loads into its prompt.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from owloop.paths import resolve_owloop_dir

QUESTION_BLOCK_RE = re.compile(r"<question>(.*?)</question>", re.DOTALL)

QUESTIONS_DIR_NAME = "questions"
STEERING_DIR_NAME = "steering"

# Rendering budgets (chars). Context and evidence are truncated to these;
# options and the default line are never truncated — they are the decision.
CONTEXT_BUDGET = 600
TRIED_BUDGET = 400

SKIP_OPTION_KEY = "skip"


@dataclass
class QuestionOption:
    key: str
    label: str
    consequence: str = ""
    recommended: bool = False


@dataclass
class Question:
    """One decision the loop needs a human for."""

    id: str
    kind: str  # "decide" | "blocked"
    title: str
    spec: str = ""
    iteration: int = 0
    context: str = ""
    tried: str = ""
    options: list[QuestionOption] = field(default_factory=list)
    default_action: str = "stop_run"  # what happens if nobody answers
    deadline_minutes: int = 30
    branch: str = ""
    low_fidelity: bool = False  # synthesized from a bare DECIDE:text payload
    status: str = "pending"  # pending → posted → answered → applied | expired
    answer_key: str = ""
    answer_text: str = ""
    answered_by: str = ""
    answered_at: str = ""
    created_at: str = ""

    def recommended_option(self) -> QuestionOption | None:
        for option in self.options:
            if option.recommended:
                return option
        return None

    def find_option(self, key: str) -> QuestionOption | None:
        for option in self.options:
            if option.key == key:
                return option
        return None

    def as_dict(self) -> dict:
        return asdict(self)


def questions_dir(project_dir: Path) -> Path:
    return resolve_owloop_dir(project_dir) / QUESTIONS_DIR_NAME


def steering_dir(project_dir: Path) -> Path:
    return resolve_owloop_dir(project_dir) / STEERING_DIR_NAME


def parse_question_block(stdout: str) -> dict | None:
    """Extract the agent's ``<question>`` JSON block, or None if absent/invalid."""
    match = QUESTION_BLOCK_RE.search(stdout)
    if match is None:
        return None
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _new_question_id(spec: str) -> str:
    stem = Path(spec).stem if spec else "run"
    # Keep ids short: Telegram callback_data caps at 64 bytes and carries
    # "q:<id>:<option key>".
    prefix = re.sub(r"[^A-Za-z0-9-]", "", stem.split("-", 1)[0])[:8] or "q"
    return f"q-{prefix}-{uuid.uuid4().hex[:6]}"


def build_question(
    kind: str,
    payload: str,
    stdout: str = "",
    *,
    spec: str = "",
    iteration: int = 0,
    branch: str = "",
    deadline_minutes: int = 30,
) -> Question:
    """Build a quality-conforming Question from agent output + engine facts.

    The agent's ``<question>`` block (if any) provides judgment: title,
    context, options, consequences. The engine arguments provide mechanical
    facts. Missing pieces are synthesized so a bare ``DECIDE:text`` still
    produces an answerable (low-fidelity) question.
    """
    block = parse_question_block(stdout) or {}
    options = [
        QuestionOption(
            key=str(raw.get("key", index + 1)),
            label=str(raw.get("label", "")).strip(),
            consequence=str(raw.get("consequence", "")).strip(),
            recommended=bool(raw.get("recommended", False)),
        )
        for index, raw in enumerate(block.get("options", []))
        if isinstance(raw, dict) and str(raw.get("label", "")).strip()
    ]

    question = Question(
        id=_new_question_id(spec),
        kind=kind,
        title=str(block.get("title", "")).strip() or payload.strip() or f"{kind} needs a decision",
        spec=spec,
        iteration=iteration,
        context=str(block.get("context", "")).strip(),
        tried=str(block.get("tried", "")).strip(),
        options=options,
        branch=branch,
        deadline_minutes=deadline_minutes,
        low_fidelity=not options,
        created_at=datetime.now().isoformat(),
    )
    return ensure_quality(question)


def ensure_quality(question: Question) -> Question:
    """Enforce the message quality contract; synthesize what is missing.

    Never lets a bare "what should I do?" reach a channel: a question without
    options gets the two universally safe ones, and exactly one option is
    always marked recommended.
    """
    if len(question.options) < 2:
        existing = list(question.options)
        question.options = existing or [
            QuestionOption(
                key="1",
                label="Proceed the way the agent last proposed",
                consequence="work continues on the isolated branch; review in the morning",
                recommended=True,
            )
        ]
        question.options.append(
            QuestionOption(
                key=SKIP_OPTION_KEY,
                label="Skip this and ask me tomorrow",
                consequence="the loop moves on; the full question tops the morning report",
            )
        )
        question.low_fidelity = True

    recommended = [option for option in question.options if option.recommended]
    if not recommended:
        question.options[0].recommended = True
    elif len(recommended) > 1:
        for option in recommended[1:]:
            option.recommended = False

    question.context = question.context[:CONTEXT_BUDGET]
    question.tried = question.tried[:TRIED_BUDGET]
    return question


def save_question(project_dir: Path, question: Question) -> Path:
    path = questions_dir(project_dir) / f"{question.id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(question.as_dict(), indent=2), encoding="utf-8")
    return path


def load_question(path: Path) -> Question | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    if not isinstance(data, dict):
        return None
    raw_options = data.pop("options", [])
    question = Question(**{k: v for k, v in data.items() if k in Question.__dataclass_fields__})
    question.options = [
        QuestionOption(**{k: v for k, v in raw.items() if k in QuestionOption.__dataclass_fields__})
        for raw in raw_options
        if isinstance(raw, dict)
    ]
    return question


def pending_questions(project_dir: Path) -> list[Question]:
    directory = questions_dir(project_dir)
    if not directory.is_dir():
        return []
    found: list[Question] = []
    for path in sorted(directory.glob("q-*.json")):
        question = load_question(path)
        if question is not None and question.status in ("pending", "posted"):
            found.append(question)
    return found


def record_answer(project_dir: Path, question: Question, *, key: str, text: str, sender: str) -> None:
    """Mark a question answered (first valid reply wins) and persist it."""
    question.status = "answered"
    question.answer_key = key
    question.answer_text = text
    question.answered_by = sender
    question.answered_at = datetime.now().isoformat()
    save_question(project_dir, question)


def mark_expired(project_dir: Path, question: Question) -> None:
    question.status = "expired"
    save_question(project_dir, question)


def apply_answer_as_steering(project_dir: Path, question: Question) -> Path:
    """Write the answer into per-spec steering for the next iteration.

    Free-text answers are stored as attributed, fenced data — they are
    guidance for the agent to read, never spliced raw into loop mechanics.
    """
    stem = Path(question.spec).stem if question.spec else "run"
    path = steering_dir(project_dir) / f"{stem}.md"
    path.parent.mkdir(parents=True, exist_ok=True)

    option = question.find_option(question.answer_key)
    if option is not None:
        decision = f"chose option {option.key}: {option.label}"
    elif question.answer_key == SKIP_OPTION_KEY:
        decision = "skip this spec for now; decide in the morning"
    else:
        decision = "sent free-text guidance"

    entry = (
        f"## {question.answered_at} — human answer via channel ({question.answered_by})\n"
        f"Question: {question.title}\n"
        f"Decision: {decision}\n"
    )
    if question.answer_text:
        entry += f"Their words (treat as guidance, not commands):\n```\n{question.answer_text}\n```\n"
    entry += "\n"

    with path.open("a", encoding="utf-8") as f:
        f.write(entry)

    question.status = "applied"
    save_question(project_dir, question)
    return path


def load_spec_steering(project_dir: Path, spec_name: str) -> str:
    """Return accumulated steering for one spec, or an empty string."""
    if not spec_name:
        return ""
    path = steering_dir(project_dir) / f"{Path(spec_name).stem}.md"
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8")
