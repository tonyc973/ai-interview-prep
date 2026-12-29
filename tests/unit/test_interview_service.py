"""Edge-case / guard-rail tests for the interview service."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import func, select

from app.agents.schemas import EvaluationReport, InterviewTurn
from app.container import Container
from app.db.base import session_scope
from app.db.models import EvaluationRow, User
from app.db.repositories import TranscriptRepository
from app.domain.enums import InterviewStatus, MessageRole, SeniorityLevel
from app.services.interview_service import InterviewStateError
from tests.fakes import FakeGateway, make_report


async def _ready_session(container: Container, user: User) -> uuid.UUID:
    prep = await container.sessions.create_session(
        user_id=user.id,
        target_role="Backend Engineer",
        target_company="Acme",
        seniority=SeniorityLevel.MID,
        job_description="Build scalable services in Python.",
        cv_text=None,
    )
    await container.sessions.run_pipeline(prep.id)
    return prep.id


async def test_start_rejects_not_ready_session(container: Container, user: User) -> None:
    prep = await container.sessions.create_session(
        user_id=user.id,
        target_role="r",
        target_company="c",
        seniority=SeniorityLevel.MID,
        job_description="jd here long enough",
        cv_text=None,
    )  # still PENDING, no question bank
    with pytest.raises(InterviewStateError):
        await container.interviews.start(prep.id, user.id)


async def test_get_state_none_for_unknown(container: Container, user: User) -> None:
    assert await container.interviews.get_state(uuid.uuid4(), user.id) is None


async def test_get_report_none_before_eval(container: Container, user: User) -> None:
    session_id = await _ready_session(container, user)
    assert await container.interviews.get_report(session_id, user.id) is None


async def test_evaluate_before_complete_raises(container: Container, user: User) -> None:
    session_id = await _ready_session(container, user)
    await container.interviews.start(session_id, user.id)  # IN_PROGRESS, not finished
    with pytest.raises(InterviewStateError):
        await container.interviews.evaluate(session_id, user.id)


async def test_start_is_idempotent(container: Container, user: User) -> None:
    session_id = await _ready_session(container, user)
    first = await container.interviews.start(session_id, user.id)
    again = await container.interviews.start(session_id, user.id)
    # No duplicate first question; same number of interviewer turns.
    assert again.asked_questions == first.asked_questions


async def test_start_failure_rolls_back_to_not_started(
    container: Container, user: User, fake_gateway: FakeGateway
) -> None:
    """A failing opening-question call must leave the interview re-startable.

    ``start`` flips the session to IN_PROGRESS before generating the first
    question. If that generation fails, the status is rolled back to
    NOT_STARTED so the idempotency guard does not later return a stranded,
    question-less IN_PROGRESS state — the user can simply retry. (Mirrors the
    evaluate() rollback contract covered above.)
    """
    session_id = await _ready_session(container, user)

    def _boom() -> InterviewTurn:
        raise RuntimeError("interviewer exploded")

    fake_gateway.overrides[InterviewTurn] = _boom

    with pytest.raises(RuntimeError, match="interviewer exploded"):
        await container.interviews.start(session_id, user.id)

    # Not stranded: back at NOT_STARTED with no interviewer turn recorded.
    after = await container.interviews.get_state(session_id, user.id)
    assert after is not None
    assert after.status == InterviewStatus.NOT_STARTED
    assert after.turns == []
    assert after.asked_questions == 0

    # A retry (now succeeding) asks the first question cleanly.
    del fake_gateway.overrides[InterviewTurn]
    resumed = await container.interviews.start(session_id, user.id)
    assert resumed.status == InterviewStatus.IN_PROGRESS
    assert len(resumed.turns) == 1
    assert resumed.turns[0].role == MessageRole.INTERVIEWER
    assert resumed.awaiting_answer is True


async def test_submit_empty_answer_rejected(container: Container, user: User) -> None:
    session_id = await _ready_session(container, user)
    await container.interviews.start(session_id, user.id)
    with pytest.raises(InterviewStateError):
        await container.interviews.submit_answer(session_id, user.id, "   ")


async def test_submit_answer_rejected_when_not_awaiting(container: Container, user: User) -> None:
    """An answer is only accepted when the interview is awaiting one.

    ``submit_answer`` is the authority on whose turn it is: it may only append a
    candidate answer when the last recorded turn is the interviewer's question.
    After a candidate turn is already the last turn — the mid-flight state an
    overlapping/double submit produces once the first call has committed its
    answer but the next interviewer question has not landed yet — a second
    submit must be rejected rather than appending two consecutive candidate
    turns (which the per-index unique constraint cannot catch and which would
    corrupt the transcript the evaluator reads).
    """
    session_id = await _ready_session(container, user)
    state = await container.interviews.start(session_id, user.id)
    assert state.awaiting_answer is True  # ends on the interviewer's question

    # Simulate the racing state: a candidate turn committed, no next question yet.
    async with session_scope() as session:
        transcripts = TranscriptRepository(session)
        next_index = await transcripts.next_turn_index(session_id)
        await transcripts.add_turn(
            session_id=session_id,
            turn_index=next_index,
            role=MessageRole.CANDIDATE,
            content="A racing answer.",
        )

    with pytest.raises(InterviewStateError, match="wait for the next question"):
        await container.interviews.submit_answer(session_id, user.id, "Another answer.")

    # Not corrupted: still exactly one candidate turn; no duplicate was appended.
    after = await container.interviews.get_state(session_id, user.id)
    assert after is not None
    assert after.status == InterviewStatus.IN_PROGRESS
    candidate_turns = [t for t in after.turns if t.role == MessageRole.CANDIDATE]
    assert len(candidate_turns) == 1


async def test_submit_answer_rejected_unless_in_progress(container: Container, user: User) -> None:
    """An answer is only accepted while the interview is IN_PROGRESS.

    ``submit_answer`` — not the UI — is the authority on interview state. It must
    refuse an answer both before the interview has started (NOT_STARTED) and once
    every question has been asked (COMPLETED); accepting one in the latter case
    would append a candidate turn *after* completion and corrupt the finished
    transcript the evaluator reads. Complements the awaiting-answer race guard.
    """
    session_id = await _ready_session(container, user)

    # Before start: the session is READY but the interview is NOT_STARTED.
    with pytest.raises(InterviewStateError, match="not in progress"):
        await container.interviews.submit_answer(session_id, user.id, "Too early.")

    # Drive the interview to COMPLETED (all questions asked).
    state = await container.interviews.start(session_id, user.id)
    for _ in range(state.total_questions):
        state = await container.interviews.submit_answer(session_id, user.id, "An answer.")
    assert state.status == InterviewStatus.COMPLETED

    # After completion: a further answer is refused rather than polluting the
    # finished transcript.
    with pytest.raises(InterviewStateError, match="not in progress"):
        await container.interviews.submit_answer(session_id, user.id, "Too late.")


async def test_submit_answer_rejected_for_unknown_or_unowned_session(
    container: Container, user: User
) -> None:
    """``submit_answer`` enforces ownership and existence before touching state.

    An unknown session id, and a real session owned by a *different* user, must
    both be rejected with the generic "Session not found" — ``get_owned`` scopes
    every write to the caller, so one user can never append answers to another
    user's interview (or an id that does not exist).
    """
    with pytest.raises(InterviewStateError, match="Session not found"):
        await container.interviews.submit_answer(uuid.uuid4(), user.id, "An answer.")

    # A real, started session owned by ``user`` is invisible to another user.
    session_id = await _ready_session(container, user)
    await container.interviews.start(session_id, user.id)
    with pytest.raises(InterviewStateError, match="Session not found"):
        await container.interviews.submit_answer(session_id, uuid.uuid4(), "An answer.")


async def test_start_evaluate_and_get_report_enforce_ownership(
    container: Container, user: User
) -> None:
    """``start``, ``evaluate`` and ``get_report`` scope every access to the caller.

    ``submit_answer`` (the write path) is covered above; these are its read /
    lifecycle siblings, which share the same ``get_owned`` guard. A fully-scored
    session owned by ``user`` must be completely invisible to a *different* user:
    they can neither (re)start it, request its evaluation, nor read its report —
    each is rejected with the generic "Session not found" (or ``None`` for the
    optional read), exactly as an unknown id is. This closes the cross-user
    data-isolation contract across every interview-service entry point, not just
    the one write path, so a crafted session id can never reach another user's
    interview or its persisted report.
    """
    other = uuid.uuid4()  # a different caller; never equal to user.id

    # An unknown session id is rejected / empty on every entry point.
    with pytest.raises(InterviewStateError, match="Session not found"):
        await container.interviews.start(uuid.uuid4(), user.id)
    with pytest.raises(InterviewStateError, match="Session not found"):
        await container.interviews.evaluate(uuid.uuid4(), user.id)
    assert await container.interviews.get_report(uuid.uuid4(), user.id) is None

    # A real session, driven all the way to a persisted report, owned by ``user``.
    session_id = await _ready_session(container, user)
    state = await container.interviews.start(session_id, user.id)
    for _ in range(state.total_questions):
        state = await container.interviews.submit_answer(session_id, user.id, "An answer.")
    report = await container.interviews.evaluate(session_id, user.id)

    # It is invisible to another user across all three entry points...
    with pytest.raises(InterviewStateError, match="Session not found"):
        await container.interviews.start(session_id, other)
    with pytest.raises(InterviewStateError, match="Session not found"):
        await container.interviews.evaluate(session_id, other)
    assert await container.interviews.get_report(session_id, other) is None

    # ...while the owner still reads their own report unchanged (no side effects
    # from the rejected cross-user calls).
    owner_report = await container.interviews.get_report(session_id, user.id)
    assert owner_report is not None
    assert owner_report.overall_score == report.overall_score


async def test_submit_answer_failure_rolls_back_the_pending_answer(
    container: Container, user: User, fake_gateway: FakeGateway
) -> None:
    """A failing mid-interview follow-up must not strand a half-written turn.

    ``submit_answer`` persists the candidate's answer and then asks the next
    question. If that generation fails transiently, the just-saved answer is
    rolled back so a retry re-submits it exactly once — rather than leaving an
    orphaned answer that a retry would duplicate (two candidate turns in a row
    with no interviewer question between, which also pollutes the transcript the
    evaluator later reads). Mirrors the start()/evaluate() rollback contract.
    """
    session_id = await _ready_session(container, user)
    state = await container.interviews.start(session_id, user.id)
    assert state.total_questions >= 2  # a follow-up must exist to fail on
    opening = [(t.role, t.content) for t in state.turns]  # [interviewer Q1]

    def _boom() -> InterviewTurn:
        raise RuntimeError("interviewer exploded")

    fake_gateway.overrides[InterviewTurn] = _boom

    with pytest.raises(RuntimeError, match="interviewer exploded"):
        await container.interviews.submit_answer(session_id, user.id, "My first answer.")

    # The pending answer was rolled back: the transcript is back to just the
    # opening question and the interview cleanly awaits an answer again.
    after = await container.interviews.get_state(session_id, user.id)
    assert after is not None
    assert after.status == InterviewStatus.IN_PROGRESS
    assert [(t.role, t.content) for t in after.turns] == opening
    assert after.awaiting_answer is True

    # A retry (now succeeding) records the answer exactly once — no duplicate.
    del fake_gateway.overrides[InterviewTurn]
    resumed = await container.interviews.submit_answer(session_id, user.id, "My first answer.")
    candidate_turns = [t for t in resumed.turns if t.role == MessageRole.CANDIDATE]
    assert len(candidate_turns) == 1
    assert candidate_turns[0].content == "My first answer."
    assert resumed.turns[-1].role == MessageRole.INTERVIEWER  # next question asked


async def test_evaluate_failure_rolls_back_to_completed(
    container: Container, user: User, fake_gateway: FakeGateway
) -> None:
    """A failing evaluator call must leave the session re-evaluable.

    The interview is rolled back from EVALUATING to COMPLETED and no partial
    report is persisted, so the user can simply retry rather than being stranded.
    """
    session_id = await _ready_session(container, user)
    state = await container.interviews.start(session_id, user.id)
    for _ in range(state.total_questions):
        state = await container.interviews.submit_answer(session_id, user.id, "An answer.")
    assert state.status == InterviewStatus.COMPLETED

    def _boom() -> EvaluationReport:
        raise RuntimeError("evaluator exploded")

    fake_gateway.overrides[EvaluationReport] = _boom

    with pytest.raises(RuntimeError, match="evaluator exploded"):
        await container.interviews.evaluate(session_id, user.id)

    after = await container.interviews.get_state(session_id, user.id)
    assert after is not None
    assert after.status == InterviewStatus.COMPLETED
    assert await container.interviews.get_report(session_id, user.id) is None


async def test_reevaluate_failure_preserves_evaluated_status(
    container: Container, user: User, fake_gateway: FakeGateway
) -> None:
    """A failed RE-evaluation must not downgrade an already-scored session.

    ``evaluate`` permits scoring an already-EVALUATED session again. If that
    second run fails transiently, the prior report is still persisted and
    visible, so the session must stay EVALUATED (not drop to COMPLETED, which
    the UI reads as "not yet scored"). The failed run also leaves the existing
    report untouched.
    """
    session_id = await _ready_session(container, user)
    state = await container.interviews.start(session_id, user.id)
    for _ in range(state.total_questions):
        state = await container.interviews.submit_answer(session_id, user.id, "An answer.")

    first = await container.interviews.evaluate(session_id, user.id)
    assert first.overall_score == 3.5  # the fake's default report
    evaluated = await container.interviews.get_state(session_id, user.id)
    assert evaluated is not None
    assert evaluated.status == InterviewStatus.EVALUATED

    def _boom() -> EvaluationReport:
        raise RuntimeError("re-evaluator exploded")

    fake_gateway.overrides[EvaluationReport] = _boom

    with pytest.raises(RuntimeError, match="re-evaluator exploded"):
        await container.interviews.evaluate(session_id, user.id)

    # Still EVALUATED: the scored session is not stranded behind "Continue".
    after = await container.interviews.get_state(session_id, user.id)
    assert after is not None
    assert after.status == InterviewStatus.EVALUATED

    # ...and the original report is intact.
    persisted = await container.interviews.get_report(session_id, user.id)
    assert persisted is not None
    assert persisted.overall_score == 3.5


async def test_evaluate_twice_replaces_report_in_place(
    container: Container, user: User, fake_gateway: FakeGateway
) -> None:
    """Re-evaluating a finished interview overwrites the single stored report.

    ``evaluate`` deliberately permits an already-EVALUATED session to be scored
    again, and ``EvaluationRow`` is unique per session, so the second run must
    UPDATE the existing row in place rather than insert a duplicate (which would
    violate the unique constraint). This guards that upsert contract.
    """
    session_id = await _ready_session(container, user)
    state = await container.interviews.start(session_id, user.id)
    for _ in range(state.total_questions):
        state = await container.interviews.submit_answer(session_id, user.id, "An answer.")
    assert state.status == InterviewStatus.COMPLETED

    first = await container.interviews.evaluate(session_id, user.id)
    assert first.overall_score == 3.5  # the fake's default report

    revised = make_report()
    revised.overall_score = 4.2
    revised.summary = "Noticeably stronger on the second attempt."
    fake_gateway.overrides[EvaluationReport] = revised

    second = await container.interviews.evaluate(session_id, user.id)
    assert second.overall_score == 4.2
    assert second.summary == "Noticeably stronger on the second attempt."

    # The persisted report reflects the latest run...
    persisted = await container.interviews.get_report(session_id, user.id)
    assert persisted is not None
    assert persisted.overall_score == 4.2
    assert persisted.summary == "Noticeably stronger on the second attempt."

    # ...and there is still exactly ONE report row for the session.
    async with session_scope() as session:
        count = await session.scalar(
            select(func.count(EvaluationRow.id)).where(EvaluationRow.session_id == session_id)
        )
    assert count == 1

    final = await container.interviews.get_state(session_id, user.id)
    assert final is not None
    assert final.status == InterviewStatus.EVALUATED
