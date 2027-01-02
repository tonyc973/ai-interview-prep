"""Prep-session service: creation, the research->questions pipeline, retrieval.

The pipeline is offloaded with ``asyncio.to_thread`` so the (blocking, sync)
CrewAI kickoff never stalls the event loop. Services stay framework-agnostic;
the UI just awaits or backgrounds these coroutines and polls ``status``. Cost
caps are enforced before any LLM work; failures move the session to FAILED with
a user-safe message and never leak internals.
"""

from __future__ import annotations

import asyncio
import uuid

from app.agents.crews import run_questions_stage, run_research_stage
from app.agents.gateway import CostLimitExceeded, GatewayError, LLMGateway, UsageLedger
from app.agents.schemas import QuestionBank, ResearchBrief
from app.config import Settings
from app.db.base import session_scope
from app.db.models import PrepSession
from app.db.repositories import SessionRepository
from app.domain.enums import AgentName, SeniorityLevel, SessionStatus
from app.logging import get_logger
from app.services.pipeline_progress import (
    EventKind,
    PipelineRun,
    ProgressHub,
    RunSnapshot,
    Stage,
)
from app.services.usage_service import UsageService

_log = get_logger("session")


class SessionInputError(ValueError):
    """Invalid session-creation input. ``user_message`` is safe to display."""

    def __init__(self, user_message: str, *, field: str | None = None) -> None:
        super().__init__(user_message)
        self.user_message = user_message
        self.field = field


class SessionService:
    def __init__(
        self, settings: Settings, gateway: LLMGateway, usage_service: UsageService
    ) -> None:
        self._settings = settings
        self._gateway = gateway
        self._usage = usage_service
        self._progress = ProgressHub()

    # -- creation -----------------------------------------------------------
    async def create_session(
        self,
        *,
        user_id: uuid.UUID,
        target_role: str,
        target_company: str,
        seniority: SeniorityLevel,
        job_description: str,
        cv_text: str | None,
    ) -> PrepSession:
        role = _require(target_role, field="role", label="Target role", max_len=200)
        company = _require(target_company, field="company", label="Target company", max_len=200)
        jd = _require(
            job_description,
            field="job_description",
            label="Job description",
            max_len=self._settings.max_jd_chars,
        )
        cv = (cv_text or "").strip() or None
        if cv is not None and len(cv) > self._settings.max_cv_chars:
            raise SessionInputError(
                f"CV must be at most {self._settings.max_cv_chars} characters.",
                field="cv_text",
            )

        async with session_scope() as session:
            prep = await SessionRepository(session).create(
                user_id=user_id,
                target_role=role,
                target_company=company,
                seniority=seniority,
                job_description=jd,
                cv_text=cv,
                interview_total_questions=self._settings.interview_default_questions,
            )
        _log.info("session.created", session_id=str(prep.id), user_id=str(user_id))
        return prep

    # -- pipeline -----------------------------------------------------------
    async def run_pipeline(self, session_id: uuid.UUID) -> None:
        """Run research -> questions for a session. Safe to launch as a task.

        Every step is also recorded in the live progress hub (see
        :meth:`live_progress`) so the session page can show what the agents are
        doing while they work.
        """
        async with session_scope() as session:
            prep = await SessionRepository(session).get(session_id)
            if prep is None:
                return
            user_id = prep.user_id
            role, company = prep.target_role, prep.target_company
            seniority, jd, cv = prep.seniority, prep.job_description, prep.cv_text

        run = self._progress.start(session_id)
        run.log(EventKind.INFO, "Pipeline started", f"{role} at {company} ({seniority.label})")
        try:
            await self._usage.assert_within_caps(user_id=user_id, session_id=session_id)
        except CostLimitExceeded as exc:
            run.log(EventKind.ERROR, "Stopped: usage budget reached", exc.user_message)
            run.finish()
            await self._set_failed(session_id, exc.user_message)
            return

        ledger = await self._usage.new_ledger(user_id=user_id, session_id=session_id)
        await self._set_status(session_id, SessionStatus.RESEARCHING)
        stage = Stage.RESEARCH
        try:
            research_model = self._settings.model_for_agent(AgentName.ROLE_RESEARCHER)
            run.start_stage(stage)
            run.log(
                EventKind.INFO,
                "Role researcher: reading your inputs",
                _input_summary(jd, cv),
                stage=stage,
            )
            run.log(
                EventKind.INFO,
                "Sources",
                f"{'Your job description and CV' if cv else 'Your job description'}, "
                f"plus the model's own knowledge of {company}. No live web search is "
                "used, so company facts may be out of date; guesses are listed under "
                "'Inferred assumptions'.",
                stage=stage,
            )
            run.log(
                EventKind.LLM,
                f"Calling {research_model}",
                "Structured output: research brief (streaming)",
                stage=stage,
            )
            brief = await asyncio.to_thread(
                run_research_stage,
                settings=self._settings,
                gateway=self._gateway,
                ledger=ledger,
                target_role=role,
                target_company=company,
                seniority=seniority,
                job_description=jd,
                cv_text=cv,
                observer=run.observer(stage),
            )
            _log_usage(run, ledger, first_entry=0, stage=stage)
            run.end_stage(stage, ok=True)
            run.log(
                EventKind.DONE,
                "Research brief ready",
                f"{len(brief.key_competencies)} competencies, "
                f"{len(brief.company_values)} company values, "
                f"{len(brief.inferred_assumptions)} inferred assumptions",
                stage=stage,
            )
            await self._store_brief(session_id, brief)

            stage = Stage.QUESTIONS
            questions_model = self._settings.model_for_agent(AgentName.QUESTION_ARCHITECT)
            entries_before = len(ledger.entries)
            run.start_stage(stage)
            run.log(
                EventKind.INFO,
                "Question architect: designing questions from the brief",
                "Technical, behavioral and company questions, each with a difficulty, "
                "a target competency and a grading rubric, plus a study plan",
                stage=stage,
            )
            run.log(
                EventKind.LLM,
                f"Calling {questions_model}",
                "Structured output: question bank (streaming)",
                stage=stage,
            )
            questions = await asyncio.to_thread(
                run_questions_stage,
                settings=self._settings,
                gateway=self._gateway,
                ledger=ledger,
                target_role=role,
                target_company=company,
                seniority=seniority,
                brief=brief,
                observer=run.observer(stage),
            )
            _log_usage(run, ledger, first_entry=entries_before, stage=stage)
            run.end_stage(stage, ok=True)
            run.log(
                EventKind.DONE,
                "Question bank ready",
                f"{len(questions.technical)} technical, {len(questions.behavioral)} behavioral, "
                f"{len(questions.company)} company questions; "
                f"{len(questions.study_plan)}-step study plan",
                stage=stage,
            )
            await self._store_questions(session_id, questions)
            _log.info("session.ready", session_id=str(session_id))
        except GatewayError as exc:
            _log.warning("session.pipeline_gateway_error", session_id=str(session_id))
            run.end_stage(stage, ok=False)
            run.log(EventKind.ERROR, "Failed", exc.user_message, stage=stage)
            await self._set_failed(session_id, exc.user_message)
        except Exception:
            _log.exception("session.pipeline_failed", session_id=str(session_id))
            message = "Preparation failed unexpectedly. Please try again."
            run.end_stage(stage, ok=False)
            run.log(EventKind.ERROR, "Failed", message, stage=stage)
            await self._set_failed(session_id, message)
        finally:
            run.finish()
            await self._usage.persist(ledger)

    def live_progress(self, prep: PrepSession) -> RunSnapshot | None:
        """The live progress of ``prep``'s latest pipeline run in this process.

        Takes a session the caller already loaded through an ownership-checked
        lookup (:meth:`get_session`), so it needs no user id of its own. Returns
        ``None`` when no run was recorded here (e.g. after a restart).
        """
        run = self._progress.get(prep.id)
        return run.snapshot() if run is not None else None

    async def retry_pipeline(self, session_id: uuid.UUID, user_id: uuid.UUID) -> bool:
        """Reset a FAILED, owned session to PENDING so its pipeline can re-run.

        Returns ``True`` when the session belonged to ``user_id`` and was in
        ``FAILED`` (the caller should then launch :meth:`run_pipeline`), else
        ``False``. Flipping the status here — instead of relying on
        ``run_pipeline`` to move it off FAILED mid-run — lets the UI reflect
        progress immediately and keeps the retry's ownership/state guard in the
        service layer rather than the page.
        """
        async with session_scope() as session:
            prep = await SessionRepository(session).get_owned(session_id, user_id)
            if prep is None or prep.status != SessionStatus.FAILED:
                return False
            prep.status = SessionStatus.PENDING
            prep.error_message = None
        _log.info("session.retry", session_id=str(session_id), user_id=str(user_id))
        return True

    # -- retrieval ----------------------------------------------------------
    async def get_session(self, session_id: uuid.UUID, user_id: uuid.UUID) -> PrepSession | None:
        async with session_scope() as session:
            return await SessionRepository(session).get_owned(session_id, user_id)

    async def list_sessions(self, user_id: uuid.UUID) -> list[PrepSession]:
        async with session_scope() as session:
            return await SessionRepository(session).list_for_user(user_id)

    @staticmethod
    def parse_brief(prep: PrepSession) -> ResearchBrief | None:
        if prep.research_brief is None:
            return None
        return ResearchBrief.model_validate(prep.research_brief)

    @staticmethod
    def parse_questions(prep: PrepSession) -> QuestionBank | None:
        if prep.question_bank is None:
            return None
        return QuestionBank.model_validate(prep.question_bank)

    # -- internal state writes ---------------------------------------------
    async def _set_status(self, session_id: uuid.UUID, status: SessionStatus) -> None:
        async with session_scope() as session:
            prep = await SessionRepository(session).get(session_id)
            if prep is not None:
                prep.status = status
                if status != SessionStatus.FAILED:
                    prep.error_message = None

    async def _store_brief(self, session_id: uuid.UUID, brief: ResearchBrief) -> None:
        async with session_scope() as session:
            prep = await SessionRepository(session).get(session_id)
            if prep is not None:
                prep.research_brief = brief.model_dump(mode="json")
                prep.status = SessionStatus.GENERATING
                prep.error_message = None

    async def _store_questions(self, session_id: uuid.UUID, questions: QuestionBank) -> None:
        async with session_scope() as session:
            prep = await SessionRepository(session).get(session_id)
            if prep is not None:
                prep.question_bank = questions.model_dump(mode="json")
                prep.status = SessionStatus.READY
                prep.error_message = None

    async def _set_failed(self, session_id: uuid.UUID, message: str) -> None:
        async with session_scope() as session:
            prep = await SessionRepository(session).get(session_id)
            if prep is not None:
                prep.status = SessionStatus.FAILED
                prep.error_message = message


def _require(value: str, *, field: str, label: str, max_len: int) -> str:
    cleaned = (value or "").strip()
    if not cleaned:
        raise SessionInputError(f"{label} is required.", field=field)
    if len(cleaned) > max_len:
        raise SessionInputError(f"{label} must be at most {max_len} characters.", field=field)
    return cleaned


def _input_summary(jd: str, cv: str | None) -> str:
    cv_part = f"CV: {len(cv):,} characters" if cv else "CV: not provided"
    return f"Job description: {len(jd):,} characters. {cv_part}."


def _log_usage(run: PipelineRun, ledger: UsageLedger, *, first_entry: int, stage: Stage) -> None:
    """Log each LLM call a stage made (model, tokens, cost, latency)."""
    for entry in ledger.entries[first_entry:]:
        run.add_usage(tokens=entry.total_tokens, cost_usd=entry.cost_usd)
        run.log(
            EventKind.LLM,
            f"{entry.model} answered in {entry.latency_ms / 1000:.1f}s",
            f"{entry.prompt_tokens:,} prompt + {entry.completion_tokens:,} completion tokens, "
            f"${entry.cost_usd:.4f}",
            stage=stage,
        )
