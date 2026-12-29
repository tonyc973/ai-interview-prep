"""Unit tests for the interview service's pure, question-planning helpers.

The competency list drives both the interviewer prompt and the evaluator rubric,
so it must stay coherent even when the research brief is missing or malformed.
The ``ResearchBrief`` schema permits an *empty* ``key_competencies`` list (an
empty list is schema-valid), so the fallback to question-derived competencies is
a reachable production path, not dead code — hence these regression tests.

``_backbone_questions`` is covered here too: its round-robin interleaving (and
the cap at ``n``) is what makes an interview *varied* — alternating technical,
behavioral, and company questions rather than front-loading one category. That
ordering only reaches production as the ``planned_question`` seed for each turn,
so the gateway-mocked service tests never assert it; a silent regression in the
interleaving or the cap would keep the whole suite green while degrading the
interview, which is exactly what these assertion-level tests guard against.
"""

from __future__ import annotations

from app.agents.schemas import InterviewQuestion, QuestionBank
from app.domain.enums import Difficulty, QuestionCategory
from app.services.interview_service import (
    _backbone_questions,
    _brief_summary,
    _competencies,
)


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


def _bank_by_category(
    technical: list[str], behavioral: list[str], company: list[str]
) -> QuestionBank:
    """Build a bank whose question ids identify their category + position, so a
    test can assert the exact interleaving ``_backbone_questions`` produces."""
    return QuestionBank(
        technical=[_question(qid, "Comp") for qid in technical],
        behavioral=[_question(qid, "Comp") for qid in behavioral],
        company=[_question(qid, "Comp") for qid in company],
        study_plan=[],
    )


def _ids(questions: list[InterviewQuestion]) -> list[str]:
    return [q.id for q in questions]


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


def test_competencies_falls_back_when_brief_entries_all_blank() -> None:
    # A list of only blank/whitespace entries is schema-valid but as useless as an
    # empty list, so it must trigger the same question-derived fallback instead of
    # seeding the prompts with empty competency names.
    brief: dict[str, object] = {"key_competencies": ["", "   ", "\t"]}
    assert _competencies(brief, _bank("Coding")) == ["Coding"]


def test_competencies_drops_blank_entries_but_keeps_usable_ones() -> None:
    # A mixed list keeps the usable (stripped) competencies and discards the blanks
    # rather than passing "System design, , Communication" to the model.
    brief: dict[str, object] = {"key_competencies": ["  System design ", "", "Communication"]}
    assert _competencies(brief, _bank("Coding")) == ["System design", "Communication"]


def test_competencies_brief_dedupes_preserving_order() -> None:
    # An LLM brief can repeat a competency (here "System design", after stripping);
    # duplicates would pad the interviewer/evaluator prompts and produce duplicate
    # axes in the evaluation radar chart, so the brief path collapses them,
    # keeping each competency's first spot.
    brief: dict[str, object] = {
        "key_competencies": ["System design", "Communication", " System design ", "Communication"]
    }
    assert _competencies(brief, _bank("Coding")) == ["System design", "Communication"]


def test_competencies_question_fallback_dedupes_preserving_order() -> None:
    bank = _bank("Coding", "System design", "Coding", "Communication")
    assert _competencies(None, bank) == ["Coding", "System design", "Communication"]


def test_competencies_question_fallback_strips_and_dedupes_whitespace_variants() -> None:
    # target_competency is a free-text schema field with no validator, so an LLM
    # question can carry a whitespace-padded variant of another. The fallback must
    # strip before deduping — exactly like the brief path — so a padded duplicate
    # ("  Coding ") collapses onto "Coding" instead of adding a duplicate axis.
    bank = _bank("Coding", "  Coding ", "System design")
    assert _competencies(None, bank) == ["Coding", "System design"]


def test_competencies_question_fallback_drops_blank_target_competencies() -> None:
    # A blank/whitespace-only target_competency is schema-valid but useless: left
    # in, it would seed the prompts with "Competencies to cover: , Coding" and add
    # a blank axis to the radar. The fallback drops it while keeping the usable one.
    bank = _bank("", "   ", "Coding")
    assert _competencies(None, bank) == ["Coding"]


def test_competencies_ultimate_fallback_when_questions_all_blank() -> None:
    # Every question carries a blank competency, so after cleaning there is nothing
    # left and the ultimate placeholder must kick in rather than an empty list.
    assert _competencies(None, _bank("", "  ")) == ["General competency"]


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


# --------------------------------------------------------------------------- #
# _backbone_questions
# --------------------------------------------------------------------------- #
def test_backbone_round_robins_across_categories() -> None:
    # One from each category per round, in technical -> behavioral -> company order.
    bank = _bank_by_category(["t1", "t2"], ["b1", "b2"], ["c1", "c2"])
    assert _ids(_backbone_questions(bank, 6)) == ["t1", "b1", "c1", "t2", "b2", "c2"]


def test_backbone_caps_at_n() -> None:
    # Stops as soon as n questions are collected, mid-round if necessary.
    bank = _bank_by_category(["t1", "t2", "t3"], ["b1", "b2"], ["c1"])
    assert _ids(_backbone_questions(bank, 4)) == ["t1", "b1", "c1", "t2"]


def test_backbone_drains_longer_buckets_after_short_ones_empty() -> None:
    # Once the shorter categories are exhausted the round-robin keeps pulling the
    # remaining questions from the longer category, preserving their order.
    bank = _bank_by_category(["t1", "t2", "t3"], ["b1"], ["c1"])
    assert _ids(_backbone_questions(bank, 10)) == ["t1", "b1", "c1", "t2", "t3"]


def test_backbone_returns_all_available_without_duplicates_when_n_exceeds_total() -> None:
    bank = _bank_by_category(["t1", "t2"], ["b1"], [])
    result = _ids(_backbone_questions(bank, 99))
    assert result == ["t1", "b1", "t2"]
    assert len(result) == len(set(result))  # no question is planned twice


def test_backbone_preserves_within_category_order() -> None:
    bank = _bank_by_category(["t1", "t2", "t3"], [], [])
    assert _ids(_backbone_questions(bank, 3)) == ["t1", "t2", "t3"]


def test_backbone_empty_when_n_non_positive() -> None:
    bank = _bank_by_category(["t1"], ["b1"], ["c1"])
    assert _backbone_questions(bank, 0) == []


def test_backbone_empty_bank_returns_empty() -> None:
    assert _backbone_questions(_empty_bank(), 5) == []
