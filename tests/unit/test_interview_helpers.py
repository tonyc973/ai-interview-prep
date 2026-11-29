"""Unit tests for the interview service's pure brief-fallback helpers.

The competency list drives both the interviewer prompt and the evaluator rubric,
so it must stay coherent even when the research brief is missing or malformed.
The ``ResearchBrief`` schema permits an *empty* ``key_competencies`` list (an
empty list is schema-valid), so the fallback to question-derived competencies is
a reachable production path, not dead code — hence these regression tests.
"""

from __future__ import annotations

from app.agents.schemas import InterviewQuestion, QuestionBank
from app.domain.enums import Difficulty, QuestionCategory
from app.services.interview_service import _brief_summary, _competencies


def _question(qid: str, competency: str) -> InterviewQuestion:
    return InterviewQuestion(
        id=qid,
        category=QuestionCategory.TECHNICAL,
        question=f"Question {qid}?",
        difficulty=Difficulty.MEDIUM,
        target_competency=competency,
        rubric="A strong answer covers trade-offs and concrete examples.",
    )


def _bank(*competencies: str) -> QuestionBank:
    return QuestionBank(
        technical=[_question(f"tech-{i}", c) for i, c in enumerate(competencies, 1)],
        behavioral=[],
        company=[],
        study_plan=[],
    )


def _empty_bank() -> QuestionBank:
    return QuestionBank(technical=[], behavioral=[], company=[], study_plan=[])


# --------------------------------------------------------------------------- #
# _competencies
# --------------------------------------------------------------------------- #
def test_competencies_prefers_brief_when_present() -> None:
    brief: dict[str, object] = {"key_competencies": ["System design", "Communication"]}
    assert _competencies(brief, _bank("Coding")) == ["System design", "Communication"]


def test_competencies_falls_back_to_questions_when_brief_missing() -> None:
    assert _competencies(None, _bank("Coding", "System design")) == ["Coding", "System design"]


def test_competencies_falls_back_when_brief_list_empty() -> None:
    # An empty key_competencies list is schema-valid but useless, so it must
    # trigger the same fallback as a missing brief.
    brief: dict[str, object] = {"key_competencies": []}
    assert _competencies(brief, _bank("Coding")) == ["Coding"]


def test_competencies_falls_back_when_brief_value_not_a_list() -> None:
    brief: dict[str, object] = {"key_competencies": "System design"}
    assert _competencies(brief, _bank("Coding")) == ["Coding"]


def test_competencies_question_fallback_dedupes_preserving_order() -> None:
    bank = _bank("Coding", "System design", "Coding", "Communication")
    assert _competencies(None, bank) == ["Coding", "System design", "Communication"]


def test_competencies_ultimate_fallback_when_nothing_available() -> None:
    assert _competencies(None, _empty_bank()) == ["General competency"]


# --------------------------------------------------------------------------- #
# _brief_summary
# --------------------------------------------------------------------------- #
def test_brief_summary_returns_role_summary_when_present() -> None:
    assert _brief_summary({"role_summary": "A backend role."}) == "A backend role."


def test_brief_summary_fallback_when_brief_missing() -> None:
    assert _brief_summary(None) == "No role summary available."


def test_brief_summary_fallback_when_role_summary_not_a_string() -> None:
    assert _brief_summary({"role_summary": ["not", "a", "string"]}) == "No role summary available."
